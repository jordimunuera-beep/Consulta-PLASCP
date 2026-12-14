import os
import sys
import tempfile
import zipfile
import xml.etree.ElementTree as ET

import psycopg
import requests

NS = {
    "a": "http://www.w3.org/2005/Atom",
    "cbc": "urn:dgpe:names:draft:codice:schema:xsd:CommonBasicComponents-2",
    "cac": "urn:dgpe:names:draft:codice:schema:xsd:CommonAggregateComponents-2",
    "pbc": "urn:dgpe:names:draft:codice-place-ext:schema:xsd:CommonBasicComponents-2",
    "pac": "urn:dgpe:names:draft:codice-place-ext:schema:xsd:CommonAggregateComponents-2",
}
BASE = "https://contrataciondelsectorpublico.gob.es/sindicacion/sindicacion_643/"

CREAR_TABLA = """
CREATE TABLE IF NOT EXISTS contratos (
  id TEXT PRIMARY KEY, expediente TEXT, estado TEXT, titulo TEXT,
  organo TEXT, tipo_contrato TEXT, cpv TEXT[], presupuesto NUMERIC,
  fecha_limite DATE, adjudicatario TEXT, importe_adjudicado NUMERIC,
  fecha_adjudicacion DATE, actualizado TIMESTAMPTZ, enlace TEXT);
CREATE INDEX IF NOT EXISTS idx_organo ON contratos (organo);
CREATE INDEX IF NOT EXISTS idx_actualizado ON contratos (actualizado);
"""

INSERTAR = """
INSERT INTO contratos VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON CONFLICT (id) DO UPDATE SET
  expediente=EXCLUDED.expediente, estado=EXCLUDED.estado, titulo=EXCLUDED.titulo,
  organo=EXCLUDED.organo, tipo_contrato=EXCLUDED.tipo_contrato, cpv=EXCLUDED.cpv,
  presupuesto=EXCLUDED.presupuesto, fecha_limite=EXCLUDED.fecha_limite,
  adjudicatario=EXCLUDED.adjudicatario, importe_adjudicado=EXCLUDED.importe_adjudicado,
  fecha_adjudicacion=EXCLUDED.fecha_adjudicacion, actualizado=EXCLUDED.actualizado,
  enlace=EXCLUDED.enlace
WHERE EXCLUDED.actualizado > contratos.actualizado
"""


def texto(nodo, ruta):
    if nodo is None:
        return ""
    f = nodo.find(ruta, NS)
    return f.text.strip() if f is not None and f.text else ""


def numero(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def fecha(s):
    return s[:10] if s else None


def leer_entrada(e):
    f = e.find("pac:ContractFolderStatus", NS)
    if f is None:
        return None
    pp = f.find("cac:ProcurementProject", NS)
    cpv = []
    if pp is not None:
        cpv = [x.text.strip() for x in pp.findall(".//cbc:ItemClassificationCode", NS) if x.text]
    tipo = texto(pp, "cbc:TypeCode")
    if not (tipo == "3" or any(c.startswith("45") for c in cpv)):
        return None
    presupuesto = pp.find("cac:BudgetAmount", NS) if pp is not None else None
    resultados = f.findall("cac:TenderResult", NS)
    nombres = [texto(r, "cac:WinningParty/cac:PartyName/cbc:Name") for r in resultados]
    importes = [
        numero(texto(r, "cac:AwardedTenderedProject/cac:LegalMonetaryTotal/cbc:TaxExclusiveAmount")) or 0
        for r in resultados
    ]
    enlace = e.find("a:link", NS)
    return (
        texto(e, "a:id"),
        texto(f, "cbc:ContractFolderID"),
        texto(f, "pbc:ContractFolderStatusCode"),
        texto(pp, "cbc:Name") or texto(e, "a:title"),
        texto(f, "pac:LocatedContractingParty/cac:Party/cac:PartyName/cbc:Name"),
        tipo,
        cpv,
        numero(texto(presupuesto, "cbc:TaxExclusiveAmount")),
        fecha(texto(f, "cac:TenderingProcess/cac:TenderSubmissionDeadlinePeriod/cbc:EndDate")),
        "; ".join(n for n in nombres if n) or None,
        sum(importes) or None,
        fecha(texto(resultados[0], "cbc:AwardDate")) if resultados else None,
        texto(e, "a:updated"),
        enlace.attrib.get("href", "") if enlace is not None else "",
    )

import time

CABECERAS = {"User-Agent": "Mozilla/5.0 (compatible; consulta-plascp/1.0)"}
LIMITE_DESCARGA = 15 * 60

CABECERAS = {"User-Agent": "Mozilla/5.0 (compatible; consulta-plascp/1.0)"}
LIMITE_DESCARGA = 50 * 60


def cargar(sufijo):
    url = f"{BASE}licitacionesPerfilesContratanteCompleto3_{sufijo}.zip"
    print(f"Descargando {url}", flush=True)
    with tempfile.NamedTemporaryFile(suffix=".zip") as tmp:
        inicio = time.time()
        total = 0
        siguiente_aviso = 25
        with requests.get(url, stream=True, timeout=(30, 120), headers=CABECERAS) as r:
            print(f"Respuesta HTTP {r.status_code}", flush=True)
            r.raise_for_status()
            for trozo in r.iter_content(chunk_size=1024 * 1024):
                tmp.write(trozo)
                total += len(trozo)
                if total // (1024 * 1024) >= siguiente_aviso:
                    print(f"  {total // (1024 * 1024)} MB en {int(time.time() - inicio)} s", flush=True)
                    siguiente_aviso += 25
                if time.time() - inicio > LIMITE_DESCARGA:
                    raise RuntimeError("Descarga demasiado lenta, se cancela")
        tmp.flush()
        print(f"Descarga completa: {total // (1024 * 1024)} MB en {int(time.time() - inicio)} s", flush=True)
        guardadas = 0
        with zipfile.ZipFile(tmp.name) as z, psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute(CREAR_TABLA)
            conn.commit()
            nombres = [n for n in z.namelist() if n.endswith(".atom")]
            print(f"{len(nombres)} ficheros .atom en el ZIP", flush=True)
            for i, nombre in enumerate(nombres, 1):
                with z.open(nombre) as fh:
                    raiz = ET.parse(fh).getroot()
                with conn.cursor() as cur:
                    for e in raiz.findall("a:entry", NS):
                        fila = leer_entrada(e)
                        if fila and fila[0] and fila[12]:
                            cur.execute(INSERTAR, fila)
                            guardadas += 1
                conn.commit()
                if i % 10 == 0:
                    print(f"  {i}/{len(nombres)} ficheros, {guardadas} filas", flush=True)
    print(f"{sufijo}: {guardadas} filas de obras guardadas", flush=True)


def main():
    periodos = sys.argv[1:] or os.environ.get("PERIODOS", "").split()
    if not periodos:
        print("Indica periodos, por ejemplo: 202601  o  2024")
        sys.exit(1)
    for p in periodos:
        cargar(p)


if __name__ == "__main__":
    main()
