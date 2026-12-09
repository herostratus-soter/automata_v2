"""Genera la comparativa antes/después de reglas.ods v2.

Antes: Excel guardado antes de reprocesar.
Después: Excel consolidado con reglas_v2.ods.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

REV = Path("/tmp/opencode/rev")
EXCEL_AFTER = Path("/mnt/terabyte/desarrollo/tmp_automatizacion/work_automata_v2/ARCHIVO_2026-09/salida_excel/2026_09_contratacion_automata.xlsx")
PDF_OUT = Path("/mnt/terabyte/desarrollo/tmp_automatizacion/COMPARATIVA_REGLAS_V2.pdf")

REQ_TO_TIPOS = {
    "CONTRATO": ["contrato_laboral"],
    "CEDULA": ["documento_id"],
    "FORMATO": ["formatos_para_la_contratacion"],
    "HV": ["hoja_de_vida"],
    "REFERENCIA P": ["referencia_personal"],
    "REFERENCIA L": ["referencia_laboral"],
    "ESTUDIOS": ["estudios"],
    "EPS": ["eps_o_adres"],
    "AFP": ["prensiones"],
    "AFC": ["cesantias"],
    "BANCO": ["cuenta_bancaria"],
    "POLICIA": ["antecedente_policia"],
    "CONTRALORIA": ["antecedente_contraloria"],
    "PROCURADURIA": ["antecedente_procuraduria"],
    "MEDICO INGRESO": ["examen_medico_ingreso"],
    "ARL": ["arl"],
    "CAJA DE COMPENSASION": ["ccf"],
    "PRUEBAS": ["pruebas_psicotecnicas", "evaluaciones_plataforma"],
    "REFERENCIACION": ["verificacion_referencias"],
    "DATA CREDITO": ["informe_datacredito"],
    "BASES": ["informe_bases"],
    "VISITA DOMICILIARIA": ["visita_domiciliaria"],
}

def main() -> None:
    before_df = pd.read_excel(REV / "excel_before.xlsx", sheet_name=0)
    after_df = pd.read_excel(EXCEL_AFTER, sheet_name=0)
    crosstabs = json.loads((REV / "crosstabs.json").read_text(encoding="utf-8"))
    final_cases = json.loads((REV / "final_cases.json").read_text(encoding="utf-8"))
    cross = crosstabs["cross"]
    cases = crosstabs["cases"]

    before_by_id = {str(r["numero de identidad del contratado"]): r for _, r in before_df.iterrows()}
    after_by_id = {str(r["numero de identidad del contratado"]): r for _, r in after_df.iterrows()}

    by_req = {
        req: {
            "eval": st["eval"],
            "before_agree": st["agree"],
            "after_agree": st["agree"],
            "cases": 0,
            "mejora": 0,
            "empeora": 0,
            "sigue_mal": 0,
            "igual_ok": 0,
            "blank": st.get("blank", 0),
        }
        for req, st in cross.items()
    }

    changed = []
    evaluaciones_nuevo = 0

    for x in cases:
        req = x["req"]
        cid = str(x["id"])
        hum = str(x["hum"]).strip()
        before_raw = str(x["rob"]).strip()

        tipos = REQ_TO_TIPOS.get(req, [])
        row = after_by_id.get(cid, {})
        after_raw = str(row.get(f"{tipos[0]}_existe", "NA")).strip() if tipos else "NA"
        if tipos and any(str(row.get(f"{tipo}_existe", "NA")).strip() == "SI" for tipo in tipos):
            after_raw = "SI"

        if "evaluaciones_plataforma" in REQ_TO_TIPOS.get(req, []) and str(row.get("evaluaciones_plataforma_existe", "NA")).strip() == "SI":
            evaluaciones_nuevo += 1

        before_ok = before_raw == hum
        after_ok = after_raw == hum
        status = "MEJORA" if not before_ok and after_ok else ("EMPEORA" if before_ok and not after_ok else ("IGUAL" if before_ok else "SIGUE MAL"))
        verdict = final_cases.get(f"{req}|{cid}", "")

        rec = {"req": req, "id": cid, "hum": hum, "before": before_raw, "after": after_raw, "veredicto": verdict, "status": status}
        if status in ("MEJORA", "EMPEORA"):
            changed.append(rec)

        st = by_req.get(req)
        if st is None:
            st = {"eval": 0, "before_agree": 0, "after_agree": 0, "cases": 0, "mejora": 0, "empeora": 0, "sigue_mal": 0, "igual_ok": 0, "blank": 0}
            by_req[req] = st

        st["cases"] += 1
        if before_ok:
            st["igual_ok"] += 1
        if after_ok:
            if not before_ok:
                st["mejora"] += 1
            else:
                st["igual_ok"] += 1
        else:
            if before_ok:
                st["empeora"] += 1
            else:
                st["sigue_mal"] += 1

        st["after_agree"] = st["before_agree"] + st["mejora"] - st["empeora"]

    total_eval = sum(v["eval"] for v in by_req.values())
    total_before = sum(v["before_agree"] for v in by_req.values())
    total_after = sum(v["after_agree"] for v in by_req.values())
    total_mejora = sum(v["mejora"] for v in by_req.values())
    total_empeora = sum(v["empeora"] for v in by_req.values())
    total_siguen_mal = sum(v["sigue_mal"] for v in by_req.values())
    total_igual_ok = total_before - total_empeora
    evaluaciones_plataforma_global = int((after_df["evaluaciones_plataforma_existe"].astype(str) == "SI").sum())

    result = {
        "total_eval": total_eval,
        "before_agree": total_before,
        "after_agree": total_after,
        "mejora": total_mejora,
        "empeora": total_empeora,
        "sigue_mal": total_siguen_mal,
        "igual_ok": total_igual_ok,
        "evaluaciones_plataforma_global": evaluaciones_plataforma_global,
        "by_req": by_req,
        "changed": changed,
    }

    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(str(PDF_OUT), pagesize=A4, leftMargin=1.5 * cm, rightMargin=1.5 * cm, topMargin=1.5 * cm, bottomMargin=1.5 * cm)
    story = [Paragraph("Comparativa reglas.ods v2: antes vs después", styles["Title"]), Spacer(1, 0.4 * cm)]
    story.append(Paragraph(
        "Total de casos estrictos evaluados: %d. Antes coincidía con humano: %d. Después: %d. Mejoras: %d. Empeoramientos: %d. Siguen mal: %d. Ya estaban bien: %d."
        % (total_eval, total_before, total_after, total_mejora, total_empeora, total_siguen_mal, total_igual_ok),
        styles["Normal"],
    ))
    story.append(Paragraph("Expedientes nuevos clasificados con `evaluaciones_plataforma` en el Excel después: %d." % evaluaciones_plataforma_global, styles["Normal"]))
    story.append(Spacer(1, 0.4 * cm))

    table_data = [["Requerimiento", "Eval", "Antes", "Después", "Mejora", "Empeora", "Delta"]]
    for req, st in sorted(by_req.items()):
        delta = st["after_agree"] - st["before_agree"]
        table_data.append([req, st["eval"], st["before_agree"], st["after_agree"], st["mejora"], st["empeora"], delta])

    table = Table(table_data, colWidths=[4 * cm, 1.1 * cm, 1.3 * cm, 1.4 * cm, 1.4 * cm, 1.4 * cm, 1.3 * cm])
    table.setStyle(TableStyle([
        ("FONT", (0, 0), (-1, -1), "Helvetica", 8),
        ("GRID", (0, 0), (-1, -1), 0.3, (0, 0, 0)),
        ("BACKGROUND", (0, 0), (-1, 0), (0.85, 0.85, 0.9)),
        ("ALIGN", (1, 0), (-1, -1), "CENTER"),
    ]))
    story.append(table)

    if changed:
        story.append(Spacer(1, 0.4 * cm))
        story.append(Paragraph("Casos que cambian por las nuevas reglas", styles["Heading2"]))
        change_data = [["Caso", "Humano", "Antes", "Después", "Veredicto", "Estado"]]
        for r in changed:
            change_data.append([f"{r['req']}|{r['id']}", r["hum"], r["before"], r["after"], r["veredicto"], r["status"]])
        change_table = Table(change_data, colWidths=[3.5 * cm, 1.4 * cm, 1.3 * cm, 1.6 * cm, 3.5 * cm, 1.4 * cm])
        change_table.setStyle(TableStyle([
            ("FONT", (0, 0), (-1, -1), "Helvetica", 8),
            ("GRID", (0, 0), (-1, -1), 0.3, (0, 0, 0)),
            ("BACKGROUND", (0, 0), (-1, 0), (0.85, 0.85, 0.9)),
        ]))
        story.append(change_table)

    doc.build(story)
    (REV / "comparativa.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "pdf": str(PDF_OUT),
        "total_eval": total_eval,
        "before_agree": total_before,
        "after_agree": total_after,
        "mejora": total_mejora,
        "empeora": total_empeora,
        "sigue_mal": total_siguen_mal,
        "igual_ok": total_igual_ok,
        "evaluaciones_plataforma_global": evaluaciones_plataforma_global,
    }, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
