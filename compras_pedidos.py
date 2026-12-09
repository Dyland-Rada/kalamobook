"""
De las ventas sin servir a los ficheros de pedido a proveedor.

Es la punta que faltaba. `seleccion_proveedor` ya sabia a quien comprarle
cada libro y `pedidos_sinli` ya sabia armar el fichero, pero habia que
darles la lista de ISBN a mano. Esto la saca de donde esta de verdad: lo
que los clientes han comprado y nadie ha servido todavia.

LA ENTRADA ES ODOO, NO SHOPIFY. El documento 09 dice "pedido confirmado en
Odoo (web, AbeBooks, Fnac o Casa del Libro)": Shopify es solo uno de los
cuatro canales. Y ademas la app de Shopify del backend no tiene permiso
read_orders, asi que leer de alli fallaba con ACCESS_DENIED (09/12/2026).
Cuenta como vendido un sale.order en estado `sale`; los borradores de
AbeBooks (`draft`) aun no son venta y no entran.

NO ENVIA NADA. Hoy somos solo receptores de SINLI. Esto arma el plan y,
con `compras_registro`, lo deja guardado como pedido en borrador.

SOLO LO NUEVO, y esto es una regla de negocio, no una precaucion mia. La
cola de pedidos sin servir arrastra meses (el mas antiguo es de agosto) y
esa cola NO se compra: se resuelve a mano. Aqui solo entra lo que se vende
a partir de la fecha de puesta en marcha (`COMPRAS_DESDE`), por dia.

Y NADA DOS VECES. Una linea de venta que ya tiene pedido a proveedor vivo
no vuelve a salir en el plan (ver `compras_registro.ya_pedidas`).
"""

import asyncio
import os
from datetime import datetime, timezone

import db
import pedidos_sinli
import seleccion_proveedor

# Nuestro buzon SINLI, del documento 09 de 30/11/2026. En el entorno por si
# cambia, pero con valor por defecto para que funcione sin configurar nada.
NUESTRO_CODIGO = os.environ.get("SINLI_CODIGO", "L0005116")
NUESTRO_EMAIL = os.environ.get("SINLI_EMAIL", "kalamo.web@gmail.com")
NUESTRO_NOMBRE = os.environ.get("SINLI_NOMBRE", "KALAMO BOOKS")

# Puesta en marcha, AAAA-MM-DD. Nada vendido antes se compra. Sin
# configurar se toma hoy, que es lo unico seguro que puede significar
# arrancar sin fecha: desde luego no "comprate los atrasos de cuatro meses".
DESDE = os.environ.get("COMPRAS_DESDE", "")

_PAGINA = 2000


def _dias(iso: str) -> int:
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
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


async def _leer_odoo(corta: str) -> dict:
    from odoo_client import OdooClient
    dominio = [["order_id.state", "=", "sale"],
               ["order_id.date_order", ">=", f"{corta} 00:00:00"],
               ["display_type", "=", False]]
    async with OdooClient(timeout=120) as o:
        lineas, offset = [], 0
        while True:
            pagina = await o.search_read(
                "sale.order.line", dominio,
                ["order_id", "product_id", "product_uom_qty",
                 "qty_delivered", "name"],
                offset=offset, limit=_PAGINA, order="id")
            lineas.extend(pagina)
            if len(pagina) < _PAGINA:
                break
            offset += _PAGINA
        pids = sorted({l["product_id"][0] for l in lineas if l.get("product_id")})
        oids = sorted({l["order_id"][0] for l in lineas if l.get("order_id")})
        productos, ventas = {}, {}
        for i in range(0, len(pids), 1000):
            for p in await o.read("product.product", pids[i:i + 1000],
                                  ["barcode", "default_code", "type"]):
                productos[p["id"]] = p
        for i in range(0, len(oids), 1000):
            for v in await o.read("sale.order", oids[i:i + 1000],
                                  ["name", "date_order", "x_canal"]):
                ventas[v["id"]] = v
    return {"lineas": lineas, "productos": productos, "ventas": ventas}


def pedidos_sin_servir(desde=None) -> dict:
    """
    Lo que se ha vendido desde la puesta en marcha y nadie ha servido.

    Cuenta lo que falta por entregar (`product_uom_qty - qty_delivered`),
    no lo vendido: un pedido servido a medias solo necesita lo que falta.
    Los servicios (gastos de envio) no son libros y no salen.
    """
    corta = corte(desde)
    crudo = asyncio.run(_leer_odoo(corta))
    porventa: dict[int, dict] = {}
    for l in crudo["lineas"]:
        falta = int(round((l.get("product_uom_qty") or 0)
                          - (l.get("qty_delivered") or 0)))
        if falta <= 0 or not l.get("product_id") or not l.get("order_id"):
            continue
        prod = crudo["productos"].get(l["product_id"][0]) or {}
        if prod.get("type") == "service":
            continue
        codigo = str(prod.get("barcode") or prod.get("default_code") or "").strip()
        venta = crudo["ventas"].get(l["order_id"][0]) or {}
        v = porventa.setdefault(l["order_id"][0], {
            "pedido": venta.get("name") or l["order_id"][1],
            "canal": venta.get("x_canal") or None,
            "creado_en": venta.get("date_order"),
            "dias": _dias(venta.get("date_order")),
            "lineas": [],
        })
        v["lineas"].append({
            "linea_venta": l["id"],
            "isbn": codigo,
            "titulo": l.get("name") or "",
            "unidades": falta,
            "es_isbn": _es_isbn(codigo),
        })
    return {"pedidos": sorted(porventa.values(), key=lambda p: p["pedido"]),
            "desde": corta, "fuente": "odoo"}


def agrupar(pedidos: list[dict], excluir: set | None = None) -> dict:
    """
    Suma por ISBN lo que hay que comprar, y aparta lo que no se puede.

    Un mismo libro pedido por tres clientes es una sola linea de tres
    unidades en el pedido al proveedor, pero hay que poder volver atras y
    decir de que ventas sale: por eso cada ISBN se lleva su lista, con el
    id de la linea de venta, que es la llave de la idempotencia.

    `excluir`: ids de lineas de venta que ya tienen pedido a proveedor.
    """
    excluir = excluir or set()
    porisbn: dict[str, dict] = {}
    sin_isbn, ya_pedidas = [], 0
    for p in pedidos:
        for l in p["lineas"]:
            if l.get("linea_venta") in excluir:
                ya_pedidas += 1
                continue
            marca = {"pedido": p["pedido"], "canal": p.get("canal"),
                     "dias": p["dias"], "unidades": l["unidades"],
                     "titulo": l["titulo"],
                     "linea_venta": l.get("linea_venta")}
            if not l["es_isbn"]:
                sin_isbn.append(dict(marca, sku=l["isbn"]))
                continue
            g = porisbn.setdefault(l["isbn"], {
                "isbn": l["isbn"], "titulo": l["titulo"],
                "unidades": 0, "pedidos": [], "origen": []})
            g["unidades"] += l["unidades"]
            g["pedidos"].append(p["pedido"])
            g["origen"].append(marca)
    return {
        "a_comprar": sorted(porisbn.values(), key=lambda x: x["isbn"]),
        "apartados_sin_isbn": sin_isbn,
        "lineas_ya_pedidas": ya_pedidas,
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
    import compras_registro
    agrupado = agrupar(crudo["pedidos"], compras_registro.ya_pedidas())
    lineas = [{"isbn": g["isbn"], "unidades": g["unidades"]}
              for g in agrupado["a_comprar"]]

    salida = {
        "status": "ok",
        "generado_en": datetime.now().isoformat(),
        "enviado": False,
        "desde": crudo["desde"],
        "fuente": crudo["fuente"],
        "pedidos_sin_servir": len(crudo["pedidos"]),
        "titulos_a_comprar": len(lineas),
        "unidades_a_comprar": sum(l["unidades"] for l in lineas),
        **agrupado,
    }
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
    origen = {g["isbn"]: g["origen"] for g in agrupado["a_comprar"]}
    titulos = {g["isbn"]: g["titulo"] for g in agrupado["a_comprar"]}
    for grupo in salida["por_proveedor"]:
        for l in grupo.get("lineas") or []:
            l["origen"] = origen.get(l["isbn"], [])
            l["de_los_pedidos"] = [o["pedido"] for o in l["origen"]]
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
