"""
Lo que los proveedores ya nos mandan: albaranes, facturas, abonos y estados.

Server A lleva tiempo guardando el DETALLE de esos documentos en sus propias
tablas -sinli_envios, sinli_facturas, sinli_abonos, sinli_estados- y hasta
ahora nadie las leia desde aqui. El dato estaba entrando a diario y no se
usaba: ni panel, ni conciliacion, ni informe.

Este modulo SOLO LEE. Esas tablas son de supabase_admin y nuestro rol no
puede hacer ALTER sobre ellas; tampoco escribe nadie desde aqui, que el
parseo es de Server A. Si alguna vez hay que guardar estado propio, va en
tabla aparte con JOIN por proveedor_email, como la pausa de proveedores.

Todo se consulta de forma defensiva: una tabla que no exista, o una columna
que Server A renombre, devuelve "existe": false en vez de reventar el panel.
"""
import db

TABLAS = {
    "envios": {
        "tabla": "sinli_envios",
        "que_es": "lineas de albaran: lo que el proveedor dice haber servido",
        "fecha": "fecha_doc",
        "recibido": "actualizado_en",
        "proveedor": "proveedor_email",
        "unidades": "cantidad",
    },
    "facturas": {
        "tabla": "sinli_facturas",
        "que_es": "cabeceras de factura, enlazadas al albaran por num_albaran",
        "fecha": "fecha_factura",
        "recibido": "actualizado_en",
        "proveedor": "proveedor_email",
        "importe": "importe",
    },
    "abonos": {
        "tabla": "sinli_abonos",
        "que_es": "devoluciones y abonos",
        "fecha": "fecha_doc",
        "recibido": "recibido_en",
        "proveedor": "proveedor_email",
        "unidades": "cantidad",
    },
    "estados": {
        "tabla": "sinli_estados",
        "que_es": "estado de pendientes: que dice el proveedor de cada ISBN",
        "fecha": "fecha_estado",
        "recibido": "recibido_en",
        "proveedor": "proveedor_email",
        "estado": "estado",
    },
    "pedidos": {
        "tabla": "pedidos",
        "que_es": "cabeceras de pedido a proveedor (emisor SINLI, aun sin usar)",
        "fecha": "fecha_pedido",
        "recibido": "creado_en",
        "proveedor": None,
        "estado": "estado",
    },
    "lineas_pedido": {
        "tabla": "lineas_pedido",
        "que_es": "lineas de esos pedidos, con los campos del PEDIDO v07",
        "fecha": None,
        "recibido": "creado_en",
        "proveedor": None,
        "unidades": "cantidad",
    },
}

# Tabla de situaciones del libro del estandar (VALPED). Se deja aqui como
# referencia, pero el inventario devuelve los valores REALES que trae la
# columna: el documento ESTADO no tiene por que usar esta misma lista y no
# conviene traducir un codigo antes de haber visto cual llega.
SITUACIONES = {
    "0": "Disponible",
    "1": "Sin existencias, disponible a corto plazo",
    "2": "Sin existencias indefinidamente",
    "3": "En reimpresion",
    "4": "Novedad, proxima publicacion",
    "5": "Sustituye edicion antigua",
    "6": "Impresion bajo demanda 1x1",
    "7": "No pertenece a su fondo o no identificado",
    "8": "Agotado",
    "9": "Descatalogado",
}


def _conn():
    return db.get_connection()


def _columnas(cur, tabla: str) -> set:
    try:
        if db.IS_POSTGRES:
            db.execute_query(cur, """
                SELECT column_name FROM information_schema.columns
                WHERE table_name = ?
            """, (tabla,))
        else:
            cur.execute(f"PRAGMA table_info({tabla})")
            return {r[1] for r in cur.fetchall()}
        return {r[0] for r in cur.fetchall()}
    except Exception:
        return set()


def _uno(cur, sql: str, params=()):
    db.execute_query(cur, sql, params)
    r = cur.fetchone()
    return r if r else None


def _ficha(cur, clave: str, meta: dict) -> dict:
    tabla = meta["tabla"]
    cols = _columnas(cur, tabla)
    if not cols:
        return {"tabla": tabla, "existe": False, "que_es": meta["que_es"]}

    out = {"tabla": tabla, "existe": True, "que_es": meta["que_es"]}
    r = _uno(cur, f"SELECT COUNT(*) FROM {tabla}")
    out["filas"] = int(r[0] or 0) if r else 0
    if not out["filas"]:
        out["vacia"] = True
        return out

    for etiqueta in ("fecha", "recibido"):
        col = meta.get(etiqueta)
        if col and col in cols:
            r = _uno(cur, f"SELECT MIN({col}), MAX({col}) FROM {tabla}")
            if r:
                out[f"{etiqueta}_desde"] = str(r[0]) if r[0] else None
                out[f"{etiqueta}_hasta"] = str(r[1]) if r[1] else None

    for etiqueta in ("unidades", "importe"):
        col = meta.get(etiqueta)
        if col and col in cols:
            r = _uno(cur, f"SELECT SUM({col}) FROM {tabla}")
            if r and r[0] is not None:
                out[etiqueta] = float(r[0])

    prov = meta.get("proveedor")
    if prov and prov in cols:
        r = _uno(cur, f"SELECT COUNT(DISTINCT {prov}) FROM {tabla}")
        out["proveedores"] = int(r[0] or 0) if r else 0

    est = meta.get("estado")
    if est and est in cols:
        db.execute_query(cur, f"""
            SELECT {est}, COUNT(*) FROM {tabla}
            GROUP BY {est} ORDER BY COUNT(*) DESC LIMIT 20
        """)
        out["valores_estado"] = {str(r[0]): int(r[1]) for r in cur.fetchall()}

    if "isbn" in cols:
        r = _uno(cur, f"SELECT COUNT(DISTINCT isbn) FROM {tabla}")
        out["isbn_distintos"] = int(r[0] or 0) if r else 0

    return out


def inventario() -> dict:
    """Que hay dentro de cada tabla: filas, fechas, proveedores y estados."""
    conn = _conn()
    cur = conn.cursor()
    try:
        tablas = {}
        for clave, meta in TABLAS.items():
            try:
                tablas[clave] = _ficha(cur, clave, meta)
            except Exception as e:
                try:
                    conn.rollback()
                except Exception:
                    pass
                tablas[clave] = {
                    "tabla": meta["tabla"], "existe": None,
                    "error": f"{type(e).__name__}: {e}"[:200]}
        return {"status": "ok", "tablas": tablas}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def por_proveedor(clave: str = "envios", dias: int = 90) -> dict:
    """Cuanto ha mandado cada proveedor en la ventana, y cuando fue la ultima."""
    meta = TABLAS.get(clave)
    if not meta:
        return {"status": "error", "message": f"no conozco '{clave}'"}
    tabla, prov = meta["tabla"], meta.get("proveedor")
    if not prov:
        return {"status": "error", "message": f"{tabla} no guarda proveedor_email"}

    conn = _conn()
    cur = conn.cursor()
    try:
        cols = _columnas(cur, tabla)
        if not cols:
            return {"status": "error", "message": f"{tabla} no existe"}
        recibido = meta.get("recibido")
        filtro = ""
        if recibido in cols:
            filtro = (f"WHERE {recibido} >= NOW() - INTERVAL '{int(dias)} days'"
                      if db.IS_POSTGRES
                      else f"WHERE {recibido} >= datetime('now', '-{int(dias)} days')")
        uds = meta.get("unidades")
        sel_uds = f", SUM({uds})" if uds and uds in cols else ", NULL"
        db.execute_query(cur, f"""
            SELECT {prov}, COUNT(*), MAX({recibido}){sel_uds}
            FROM {tabla} {filtro}
            GROUP BY {prov} ORDER BY COUNT(*) DESC
        """)
        filas = [{
            "proveedor_email": r[0],
            "filas": int(r[1] or 0),
            "ultimo": str(r[2]) if r[2] else None,
            "unidades": float(r[3]) if r[3] is not None else None,
        } for r in cur.fetchall()]
        return {"status": "ok", "tabla": tabla, "dias": dias,
                "proveedores": filas, "total_filas": sum(f["filas"] for f in filas)}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def albaranes(proveedor: str | None = None, isbn: str | None = None,
              dias: int = 30, limit: int = 200) -> dict:
    """Las lineas de albaran tal y como entraron."""
    conn = _conn()
    cur = conn.cursor()
    try:
        cols = _columnas(cur, "sinli_envios")
        if not cols:
            return {"status": "error", "message": "sinli_envios no existe"}
        where, args = [], []
        if proveedor:
            where.append("proveedor_email = ?")
            args.append(proveedor)
        if isbn:
            where.append("isbn = ?")
            args.append(isbn)
        if dias and "fecha_doc" in cols:
            where.append(f"fecha_doc >= CURRENT_DATE - {int(dias)}"
                         if db.IS_POSTGRES
                         else f"fecha_doc >= date('now', '-{int(dias)} days')")
        sql = """
            SELECT num_albaran, fecha_doc, proveedor_email, isbn, titulo,
                   cantidad, precio_sin_iva, precio_con_iva, descuento
            FROM sinli_envios
        """
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += f" ORDER BY fecha_doc DESC, num_albaran LIMIT {int(limit)}"
        db.execute_query(cur, sql, tuple(args))
        return {"status": "ok", "lineas": [{
            "num_albaran": r[0], "fecha": str(r[1]) if r[1] else None,
            "proveedor_email": r[2], "isbn": r[3], "titulo": r[4],
            "cantidad": int(r[5] or 0),
            "precio_sin_iva": float(r[6]) if r[6] is not None else None,
            "precio_con_iva": float(r[7]) if r[7] is not None else None,
            "descuento": float(r[8]) if r[8] is not None else None,
        } for r in cur.fetchall()]}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def conciliacion(dias: int = 90, proveedor: str | None = None,
                 solo_sin_factura: bool = False, limit: int = 500) -> dict:
    """
    Albaran contra factura: que nos han servido y que de eso esta facturado.

    Es la conciliacion que SI se puede hacer hoy. La del acta -pedido contra
    factura- necesita que primero salgan pedidos nuestros, y la tabla
    `pedidos` esta ahi esperando a que el emisor los escriba.
    """
    conn = _conn()
    cur = conn.cursor()
    try:
        if not _columnas(cur, "sinli_envios"):
            return {"status": "error", "message": "sinli_envios no existe"}
        hay_facturas = bool(_columnas(cur, "sinli_facturas"))

        where, args = [], []
        if proveedor:
            where.append("e.proveedor_email = ?")
            args.append(proveedor)
        if dias:
            where.append(f"e.fecha_doc >= CURRENT_DATE - {int(dias)}"
                         if db.IS_POSTGRES
                         else f"e.fecha_doc >= date('now', '-{int(dias)} days')")
        filtro = (" WHERE " + " AND ".join(where)) if where else ""

        if hay_facturas:
            sql = f"""
                SELECT e.proveedor_email, e.num_albaran, MIN(e.fecha_doc),
                       COUNT(*), SUM(e.cantidad),
                       SUM(e.cantidad * COALESCE(e.precio_sin_iva, 0)),
                       MAX(f.num_factura), MAX(f.importe), MAX(f.fecha_factura)
                FROM sinli_envios e
                LEFT JOIN sinli_facturas f
                       ON f.num_albaran = e.num_albaran
                      AND f.proveedor_email = e.proveedor_email
                {filtro}
                GROUP BY e.proveedor_email, e.num_albaran
                ORDER BY MIN(e.fecha_doc) DESC
                LIMIT {int(limit)}
            """
        else:
            sql = f"""
                SELECT e.proveedor_email, e.num_albaran, MIN(e.fecha_doc),
                       COUNT(*), SUM(e.cantidad),
                       SUM(e.cantidad * COALESCE(e.precio_sin_iva, 0)),
                       NULL, NULL, NULL
                FROM sinli_envios e
                {filtro}
                GROUP BY e.proveedor_email, e.num_albaran
                ORDER BY MIN(e.fecha_doc) DESC
                LIMIT {int(limit)}
            """
        db.execute_query(cur, sql, tuple(args))
        filas = []
        for r in cur.fetchall():
            servido = float(r[5] or 0)
            facturado = float(r[7]) if r[7] is not None else None
            fila = {
                "proveedor_email": r[0],
                "num_albaran": r[1],
                "fecha": str(r[2]) if r[2] else None,
                "lineas": int(r[3] or 0),
                "unidades": int(r[4] or 0),
                "servido_sin_iva": round(servido, 2),
                "num_factura": r[6],
                "importe_factura": facturado,
                "fecha_factura": str(r[8]) if r[8] else None,
                "facturado": r[6] is not None,
            }
            if facturado is not None and servido:
                fila["diferencia"] = round(facturado - servido, 2)
            filas.append(fila)
        if solo_sin_factura:
            filas = [f for f in filas if not f["facturado"]]
        return {
            "status": "ok", "dias": dias, "hay_facturas": hay_facturas,
            "albaranes": filas,
            "totales": {
                "albaranes": len(filas),
                "sin_factura": len([f for f in filas if not f["facturado"]]),
                "unidades": sum(f["unidades"] for f in filas),
                "servido_sin_iva": round(sum(f["servido_sin_iva"] for f in filas), 2),
            },
        }
    finally:
        try:
            conn.close()
        except Exception:
            pass


def pendientes(proveedor: str | None = None, limit: int = 300) -> dict:
    """El ultimo estado que nos ha dado cada proveedor de cada ISBN."""
    conn = _conn()
    cur = conn.cursor()
    try:
        cols = _columnas(cur, "sinli_estados")
        if not cols:
            return {"status": "error", "message": "sinli_estados no existe"}
        where, args = [], []
        if proveedor:
            where.append("proveedor_email = ?")
            args.append(proveedor)
        filtro = (" WHERE " + " AND ".join(where)) if where else ""
        db.execute_query(cur, f"""
            SELECT proveedor_email, isbn, titulo, estado, MAX(fecha_estado)
            FROM sinli_estados {filtro}
            GROUP BY proveedor_email, isbn, titulo, estado
            ORDER BY MAX(fecha_estado) DESC
            LIMIT {int(limit)}
        """, tuple(args))
        return {"status": "ok", "lineas": [{
            "proveedor_email": r[0], "isbn": r[1], "titulo": r[2],
            "estado": str(r[3]) if r[3] is not None else None,
            "significado": SITUACIONES.get(str(r[3]).strip() if r[3] else ""),
            "fecha": str(r[4]) if r[4] else None,
        } for r in cur.fetchall()]}
    finally:
        try:
            conn.close()
        except Exception:
            pass
