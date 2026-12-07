"""
De los pedidos de clientes sin servir a los ficheros de pedido a proveedor.

Es la punta que faltaba. `seleccion_proveedor` ya sabia a quien comprarle
cada libro y `pedidos_sinli` ya sabia armar el fichero, pero habia que
darles la lista de ISBN a mano. Esto la saca de donde esta de verdad: lo
que los clientes han comprado en la tienda y nadie ha servido todavia.

NO ENVIA NADA, y no es una limitacion temporal que se me haya olvidado:
hoy somos solo receptores de SINLI. No estamos dados de alta como emisores
en ningun proveedor, asi que aunque hubiera envio no habria a donde mandarlo.
Esto deja los ficheros listos para mirarlos y para enseñarselos al
proveedor cuando pida una muestra.

SOLO LO NUEVO, y esto es una regla de negocio, no una precaucion mia. La
cola de pedidos sin servir arrastra meses (el mas antiguo es de agosto) y
esa cola NO se compra: se resuelve a mano. Aqui solo entra lo que se vende
a partir de la fecha de puesta en marcha.

El corte es por DIA, no por hora. El filtro de fechas de Shopify respeta el
dia pero ignora la hora que le pongas, asi que "desde las 14:00" no existe:
si se arranca a media tarde, o se acepta lo que ya se haya vendido hoy, o
se pone la fecha de mañana.
"""

import os
from datetime import datetime, timezone

import db
import pedidos_sinli
import seleccion_proveedor
import shopify_api

# Nuestro buzon SINLI, del documento 09 de 30/11/2026. En el entorno por si
# cambia, pero con valor por defecto para que funcione sin configurar nada.
NUESTRO_CODIGO = os.environ.get("SINLI_CODIGO", "L0005116")
NUESTRO_EMAIL = os.environ.get("SINLI_EMAIL", "kalamo.web@gmail.com")
NUESTRO_NOMBRE = os.environ.get("SINLI_NOMBRE", "KALAMO BOOKS")

# Puesta en marcha, AAAA-MM-DD. Nada vendido antes se compra. Sin
# configurar se toma hoy, que es lo unico seguro que puede significar
# arrancar sin fecha: desde luego no "comprate los atrasos de cuatro meses".
DESDE = os.environ.get("COMPRAS_DESDE", "")

_CONSULTA = """
query($cursor: String, $filtro: String) {
  orders(first: 100, after: $cursor, query: $filtro, sortKey: CREATED_AT) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      name
      createdAt
      lineItems(first: 100) {
        pageInfo { hasNextPage }
        nodes { id title quantity unfulfilledQuantity sku }
      }
    }
  }
}
"""


def _dias(iso: str) -> int:
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        return max(0, (datetime.now(timezone.utc) - t).days)
    except Exception:
        return -1


def _es_isbn(valor) -> bool:
    s = "".join(c for c in str(valor or "") if c.isdigit())
    return len(s) == 13 and s[:3] in ("978", "979")


def corte(desde=None) -> str:
    """La fecha a partir de la cual se compra. Hoy si nadie dice otra cosa."""
    v = str(desde or DESDE or "").strip()
    if not v:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        return datetime.strptime(v[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise ValueError(f"fecha de puesta en marcha no valida: {v!r}"
                         " (se espera AAAA-MM-DD)")


def pedidos_sin_servir(desde=None, maximo_paginas: int = 20) -> dict:
    """
    Lo que se ha vendido desde la puesta en marcha y nadie ha servido.

    Cuenta `unfulfilledQuantity` y no `quantity`: un pedido servido a
    medias solo necesita que se compre lo que falta.
    """
    corta = corte(desde)
    filtro = ("fulfillment_status:unfulfilled AND status:open"
              f" AND created_at:>={corta}")
    pedidos, cursor, paginas, truncadas = [], None, 0, []
    while paginas < maximo_paginas:
        r = shopify_api.graphql(_CONSULTA, {"cursor": cursor,
                                            "filtro": filtro})
        bloque = (((r or {}).get("data") or {}).get("orders") or {})
        for o in bloque.get("nodes") or []:
            li = o.get("lineItems") or {}
            if (li.get("pageInfo") or {}).get("hasNextPage"):
                truncadas.append(o.get("name"))
            lineas = []
            for l in li.get("nodes") or []:
                uds = int(l.get("unfulfilledQuantity") or 0)
                if uds <= 0:
                    continue
                lineas.append({
                    "isbn": str(l.get("sku") or "").strip(),
                    "titulo": l.get("title") or "",
                    "unidades": uds,
                    "es_isbn": _es_isbn(l.get("sku")),
                })
            if lineas:
                pedidos.append({
                    "pedido": o.get("name"),
                    "creado_en": o.get("createdAt"),
                    "dias": _dias(o.get("createdAt")),
                    "lineas": lineas,
                })
        pagina = bloque.get("pageInfo") or {}
        paginas += 1
        if not pagina.get("hasNextPage"):
            break
        cursor = pagina.get("endCursor")
    return {"pedidos": pedidos, "paginas": paginas,
            "lineas_truncadas": truncadas, "desde": corta}


def agrupar(pedidos: list[dict]) -> dict:
    """
    Suma por ISBN lo que hay que comprar, y aparta lo que no se puede.

    Un mismo libro pedido por tres clientes es una sola linea de tres
    unidades en el pedido al proveedor, pero hay que poder volver atras y
    decir de que pedidos sale: por eso cada ISBN se lleva su lista.
    """
    porisbn: dict[str, dict] = {}
    sin_isbn = []
    for p in pedidos:
        for l in p["lineas"]:
            marca = {"pedido": p["pedido"], "dias": p["dias"],
                     "unidades": l["unidades"], "titulo": l["titulo"]}
            if not l["es_isbn"]:
                sin_isbn.append(dict(marca, sku=l["isbn"]))
                continue
            g = porisbn.setdefault(l["isbn"], {
                "isbn": l["isbn"], "titulo": l["titulo"],
                "unidades": 0, "pedidos": []})
            g["unidades"] += l["unidades"]
            g["pedidos"].append(p["pedido"])
    return {
        "a_comprar": sorted(porisbn.values(), key=lambda x: x["isbn"]),
        "apartados_sin_isbn": sin_isbn,
    }


def _datos_proveedor(emails: list[str]) -> dict:
    """codigo_sinli, email_sinli y nombre de cada proveedor del plan."""
    if not emails:
        return {}
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        marcas = ", ".join("?" for _ in emails)
        db.execute_query(cur, f"""
            SELECT email_sinli, codigo_sinli, nombre
            FROM proveedores WHERE email_sinli IN ({marcas})
        """, tuple(emails))
        return {e: {"email": e, "codigo_sinli": c, "nombre": n}
                for e, c, n in cur.fetchall()}
    finally:
        conn.close()


def plan_desde_pedidos(preferencia: list[str] | None = None,
                       exigir_fresco: bool = False,
                       desde=None,
                       con_ficheros: bool = True,
                       codigo_base: str = "KB") -> dict:
    """
    La cadena entera, en seco: ventas nuevas -> que comprar -> a quien ->
    fichero por proveedor.

    `con_ficheros=False` para ver solo el reparto sin armar nada, que es
    mas rapido y es lo que quiere una pantalla.
    """
    crudo = pedidos_sin_servir(desde)
    agrupado = agrupar(crudo["pedidos"])
    lineas = [{"isbn": g["isbn"], "unidades": g["unidades"]}
              for g in agrupado["a_comprar"]]

    salida = {
        "status": "ok",
        "generado_en": datetime.now().isoformat(),
        "enviado": False,
        "desde": crudo["desde"],
        "pedidos_sin_servir": len(crudo["pedidos"]),
        "titulos_a_comprar": len(lineas),
        "unidades_a_comprar": sum(l["unidades"] for l in lineas),
        **agrupado,
    }
    if crudo["lineas_truncadas"]:
        salida.setdefault("avisos", []).append(
            "Pedidos con mas de 100 lineas, leidas solo las primeras: "
            + ", ".join(crudo["lineas_truncadas"][:5]))
    if not lineas:
        salida["por_proveedor"] = []
        return salida

    reparto = seleccion_proveedor.elegir_lote(
        lineas, preferencia, exigir_fresco)
    salida["por_proveedor"] = reparto.get("por_proveedor") or []
    salida["sin_salida"] = reparto.get("sin_salida") or []
    salida["avisos"] = (salida.get("avisos") or []) + (
        reparto.get("avisos") or [])

    # De cada ISBN, de que pedidos de cliente sale. Sin esto el pedido al
    # proveedor es un numero sin origen y no se puede defender.
    origen = {g["isbn"]: g["pedidos"] for g in agrupado["a_comprar"]}
    titulos = {g["isbn"]: g["titulo"] for g in agrupado["a_comprar"]}
    for grupo in salida["por_proveedor"]:
        for l in grupo.get("lineas") or []:
            l["de_los_pedidos"] = origen.get(l["isbn"], [])
            l["titulo"] = titulos.get(l["isbn"], "")

    if con_ficheros:
        salida["ficheros"] = _ficheros(salida["por_proveedor"], codigo_base)
    return salida


def _ficheros(por_proveedor: list[dict], codigo_base: str) -> list[dict]:
    """Un fichero PEDIDO v07 por proveedor. Si falta un dato, lo dice."""
    datos = _datos_proveedor([g["proveedor_email"] for g in por_proveedor])
    emisor = {"codigo_sinli": NUESTRO_CODIGO, "email": NUESTRO_EMAIL,
              "nombre": NUESTRO_NOMBRE}
    hoy = datetime.now().strftime("%y%m%d")
    salida = []
    for i, grupo in enumerate(por_proveedor, start=1):
        prov = datos.get(grupo["proveedor_email"]) or {}
        ficha = {"proveedor_email": grupo["proveedor_email"],
                 "nombre": grupo.get("nombre"),
                 "lineas": len(grupo.get("lineas") or []),
                 "unidades": grupo.get("unidades")}
        if not prov.get("codigo_sinli"):
            ficha["error"] = ("Sin codigo_sinli en la tabla de proveedores: "
                              "no se le puede mandar un PEDIDO.")
            salida.append(ficha)
            continue
        destino = {"codigo_sinli": prov["codigo_sinli"],
                   "email": prov.get("email") or grupo["proveedor_email"],
                   "nombre": prov.get("nombre") or grupo.get("nombre") or ""}
        lineas = [{"isbn": l["isbn"], "titulo": l.get("titulo") or "",
                   "cantidad": l["unidades"], "origen": "C"}
                  for l in grupo.get("lineas") or []]
        try:
            r = pedidos_sinli.construir(
                {"codigo": f"{codigo_base}{hoy}{i:02d}", "tipo": "N"},
                lineas, emisor, destino, i)
            r.pop("bytes", None)
            ficha.update({"codigo_pedido": f"{codigo_base}{hoy}{i:02d}",
                          "fichero": r.get("nombre_fichero"),
                          "asunto": r.get("asunto"),
                          "registros": r.get("registros"),
                          "contenido": r.get("contenido")})
        except Exception as e:
            ficha["error"] = f"{type(e).__name__}: {e}"[:300]
        salida.append(ficha)
    return salida
