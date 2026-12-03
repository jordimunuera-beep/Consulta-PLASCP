import os
import xml.etree.ElementTree as ET
from typing import Optional
import httpx
from mcp.server.mcpserver import MCPServer

PORT = int(os.environ.get("PORT", 8000))

mcp = MCPServer("placsp-open-data")

FEEDS = {
    "licitaciones": "https://contrataciondelestado.es/sindicacion/sindicacion_643/licitacionesPerfilesContratanteCompleto3.atom",
    "agregadas": "https://contrataciondelestado.es/sindicacion/sindicacion_643/licitacionesPerfilesContratanteCompleto3.atom",
    "menores": "https://contrataciondelestado.es/sindicacion/sindicacion_643/licitacionesPerfilesContratanteCompleto3.atom",
}

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "cbc": "urn:dgpe:names:draft:codice:schema:xsd:CommonBasicComponents-2",
    "cac": "urn:dgpe:names:draft:codice:schema:xsd:CommonAggregateComponents-2",
    "cbc-place-ext": "urn:dgpe:names:draft:codice-place-ext:schema:xsd:CommonBasicComponents-2",
    "cac-place-ext": "urn:dgpe:names:draft:codice-place-ext:schema:xsd:CommonAggregateComponents-2",
}

def _text(node: Optional[ET.Element], path: str) -> str:
    if node is None:
        return ""
    found = node.find(path, NS)
    return found.text.strip() if found is not None and found.text else ""

def _parse_entry(entry: ET.Element) -> dict:
    folder = entry.find("cac-place-ext:ContractFolderStatus", NS)
    project = folder.find("cac:ProcurementProject", NS) if folder is not None else None
    budget = project.find("cac:BudgetAmount", NS) if project is not None else None
    party = (
        folder.find("cac-place-ext:LocatedContractingParty/cac:Party", NS)
        if folder is not None
        else None
    )
    tender = folder.find("cac:TenderingProcess", NS) if folder is not None else None

    cpvs = [
        el.text.strip()
        for el in (
            project.findall("cac:RequiredCommodityClassification/cbc:ItemClassificationCode", NS)
            if project is not None
            else []
        )
        if el.text
    ]

    amount_str = _text(budget, "cbc:TaxExclusiveAmount") or _text(budget, "cbc:TotalAmount")
    try:
        amount = float(amount_str) if amount_str else None
    except ValueError:
        amount = None

    link_el = entry.find("atom:link", NS)
    return {
        "id": _text(entry, "atom:id"),
        "expediente": _text(folder, "cbc:ContractFolderID"),
        "estado": _text(folder, "cbc-place-ext:ContractFolderStatusCode"),
        "titulo": _text(project, "cbc:Name") or _text(entry, "atom:title"),
        "organo": _text(party, "cac:PartyName/cbc:Name"),
        "cpv": cpvs,
        "presupuesto_sin_iva": amount,
        "fecha_limite": _text(tender, "cac:TenderSubmissionDeadlinePeriod/cbc:EndDate"),
        "actualizado": _text(entry, "atom:updated"),
        "enlace": link_el.attrib.get("href", "") if link_el is not None else "",
    }

async def _fetch_feed_pages(feed_url: str, max_pages: int = 2) -> list[dict]:
    entries_by_id: dict[str, dict] = {}
    url = feed_url
    headers = {"User-Agent": "PLACSP-MCP-Client/1.0"}

    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True, headers=headers) as client:
        for _ in range(max_pages):
            if not url:
                break
            resp = await client.get(url)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)

            for entry in root.findall("atom:entry", NS):
                parsed = _parse_entry(entry)
                eid = parsed["id"]
                if eid not in entries_by_id or parsed["actualizado"] > entries_by_id[eid]["actualizado"]:
                    entries_by_id[eid] = parsed

            next_link = root.find("atom:link[@rel='next']", NS)
            url = next_link.attrib.get("href", "") if next_link is not None else ""

    return list(entries_by_id.values())

@mcp.tool()
async def buscar_licitaciones_placsp(
    palabra_clave: str = "",
    cpv_prefijo: str = "",
    importe_minimo: float = 0.0,
    solo_abiertas: bool = False,
    fuente: str = "licitaciones",
    paginas_atom: int = 2,
    limite_resultados: int = 15,
) -> list[dict]:
    """
    Busca licitaciones recientes directamente en los feeds Atom XML oficiales de PLACSP.

    Args:
        palabra_clave: Texto a buscar en título u órgano de contratación.
        cpv_prefijo: Prefijo de código CPV (ej. "72" para servicios TI, "48" para software).
        importe_minimo: Presupuesto base mínimo sin IVA en euros.
        solo_abiertas: True para filtrar solo expedientes en estado PUB (Publicada).
        fuente: "licitaciones" (PLACSP), "agregadas" (CC.AA.) o "menores" (contratos menores).
        paginas_atom: Número de ficheros .atom a leer (1 fichero ≈ 500 expedientes).
        limite_resultados: Máximo de resultados a devolver.
    """
    feed_url = FEEDS.get(fuente)
    if not feed_url:
        return [{"error": f"Fuente no válida. Usa: {', '.join(FEEDS.keys())}"}]

    paginas = max(1, min(paginas_atom, 4))
    items = await _fetch_feed_pages(feed_url, max_pages=paginas)

    kw = palabra_clave.lower().strip()
    resultados = []

    for item in items:
        if solo_abiertas and item["estado"] != "PUB":
            continue
        if cpv_prefijo and not any(c.startswith(cpv_prefijo) for c in item["cpv"]):
            continue
        if importe_minimo > 0 and (item["presupuesto_sin_iva"] is None or item["presupuesto_sin_iva"] < importe_minimo):
            continue
        if kw and kw not in item["titulo"].lower() and kw not in item["organo"].lower():
            continue
        resultados.append(item)
        if len(resultados) >= limite_resultados:
            break

    return resultados

if __name__ == "__main__":
    mcp.run(
        transport="streamable-http",
        host="0.0.0.0",
        port=PORT,
        stateless_http=True,
    )
