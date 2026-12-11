"""
Lo que pedimos a los proveedores, guardado. Funciona como una BOLSA.

Hasta aqui sabiamos todo de lo que nos mandan (albaranes, facturas, estados)
y nada de lo que pedimos. Este modulo escribe lo que se pide en `pedidos` +
`lineas_pedido`, las tablas del PEDIDO v07 que llevaban meses vacias.

El ciclo, pensado para servirlo todo desde Burriana:

  1. RECOGER. Las ventas confirmadas en Odoo que nadie ha pedido todavia se
     reparten por proveedor y se suman a la bolsa de cada uno: un pedido en
     estado `borrador`, uno solo abierto por proveedor. Se puede recoger diez
     veces al dia; una linea de venta ya recogida no vuelve a entrar.
  2. GENERAR. Cuando se decide que una bolsa sale (porque llega al minimo, o
     porque toca), se le asigna el numero de transmision SINLI, se arma el
     fichero PEDIDO v07 y pasa a `generado`. Desde ese momento es inmutable:
     lo siguiente que se venda abre una bolsa nueva.
  3. ENVIAR. Todavia no existe. `generado` es exactamente "listo para mandar".

Por que asi y no un pedido por corrida: AZETA tiene minimo de 150 EUR netos
y los demas lo agradecen igual. Un pedido por corrida mandaria diez pedidos
de dos libros al dia al mismo proveedor.

Lo que falta en las tablas de supabase_admin (sin ALTER posible) va en las
nuestras: `compras_pedido_extra` (email del proveedor, transmision, fichero)
y `compras_origen` (de que linea de venta sale cada unidad: idempotencia).
"""
import json
import os
from datetime import date, datetime

import db
import pedidos_sinli

ESTADOS = ("borrador", "generado", "enviado", "confirmado",
           "servido_parcial", "servido", "anulado")
VIVOS = ("borrador", "generado", "enviado", "confirmado", "servido_parcial")

# Proveedores a los que se les pide que guarden pendientes (S en la linea).
# Vacio = a nadie. La lista la decide Kalamo, no el codigo.
PENDIENTES_SI = {e.strip().lower() for e in
                 os.environ.get("COMPRAS_PENDIENTES_SI", "").split(",")
                 if e.strip()}

CERROJO = 7151116

_DDL = (
    """
    CREATE TABLE IF NOT EXISTS compras_pedido_extra (
        pedido_id INTEGER PRIMARY KEY,
        proveedor_email TEXT NOT NULL,
        transmision INTEGER,
        fichero TEXT,
        asunto TEXT,
        desde DATE,
        plan JSONB,
        creado_en TIMESTAMP DEFAULT NOW()
    )
    """,
    "ALTER TABLE compras_pedido_extra ADD COLUMN IF NOT EXISTS generado_en TIMESTAMP",
    "ALTER TABLE compras_pedido_extra ADD COLUMN IF NOT EXISTS codigo_sinli TEXT",
    """
    CREATE TABLE IF NOT EXISTS compras_origen (
        id SERIAL PRIMARY KEY,
        pedido_id INTEGER NOT NULL,
        linea_pedido_id INTEGER,
        isbn TEXT NOT NULL,
        linea_venta INTEGER NOT NULL,
        venta TEXT,
        canal TEXT,
        unidades INTEGER NOT NULL,
        creado_en TIMESTAMP DEFAULT NOW()
    )
    """,
    "ALTER TABLE compras_origen ADD COLUMN IF NOT EXISTS fecha_venta TIMESTAMP",
    "CREATE INDEX IF NOT EXISTS compras_origen_venta ON compras_origen (linea_venta)",
    "CREATE INDEX IF NOT EXISTS compras_origen_pedido ON compras_origen (pedido_id)",
    "CREATE SEQUENCE IF NOT EXISTS sinli_transmision_seq START 1",
    # AZETA no va por SINLI sino por su servicio web: lo que contesta se guarda.
    "ALTER TABLE compras_pedido_extra ADD COLUMN IF NOT EXISTS azeta_pedido TEXT",
    "ALTER TABLE compras_pedido_extra ADD COLUMN IF NOT EXISTS azeta_respuesta JSONB",
    "ALTER TABLE compras_pedido_extra ADD COLUMN IF NOT EXISTS azeta_comprobado_en TIMESTAMP",
    "ALTER TABLE compras_pedido_extra ADD COLUMN IF NOT EXISTS azeta_enviado_en TIMESTAMP",
)

_schema_ok = False


def ensure_schema():
    global _schema_ok
    if _schema_ok:
        return
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        for sql in _DDL:
            cur.execute(sql)
        conn.commit()
        _schema_ok = True
    finally:
        conn.close()


def esquema() -> dict:
    """Columnas, defectos y restricciones reales de las tablas del registro."""
    ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        out = {}
        for t in ("pedidos", "lineas_pedido", "compras_pedido_extra",
                  "compras_origen"):
            db.execute_query(cur, """
                SELECT column_name, data_type, character_maximum_length,
                       is_nullable, column_default
                FROM information_schema.columns
                WHERE table_name = ? ORDER BY ordinal_position
            """, (t,))
            cols = [{"columna": r[0], "tipo": r[1], "largo": r[2],
                     "nulo": r[3] == "YES", "defecto": r[4]}
                    for r in cur.fetchall()]
            db.execute_query(cur, """
                SELECT c.conname, pg_get_constraintdef(c.oid)
                FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid
                WHERE t.relname = ?
            """, (t,))
            out[t] = {"columnas": cols,
                      "restricciones": {r[0]: r[1] for r in cur.fetchall()}}
        return out
    finally:
        conn.close()


def _vivas(cur) -> set:
    marcas = ", ".join("?" for _ in VIVOS)
    db.execute_query(cur, f"""
        SELECT DISTINCT o.linea_venta FROM compras_origen o
        JOIN pedidos p ON p.id = o.pedido_id WHERE p.estado IN ({marcas})
    """, VIVOS)
    return {r[0] for r in cur.fetchall()}


def ya_pedidas() -> set:
    """Lineas de venta de Odoo que ya estan en una bolsa o pedido vivo."""
    ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        return _vivas(cur)
    finally:
        conn.close()


# Documentos de trabajo: el buzon que los manda es con el que se opera.
# AZETA tiene dos: LIB01192 (albaranes, estados, facturas) y L0002703, que
# solo manda el catalogo (LIBROS). El pedido va al primero.
_OPERATIVOS = ("ENVIO", "ESTADO", "FACTUL", "ABONO", "CAMPRE", "CEGALD")


def codigos_sinli(emails: list[str]) -> dict:
    """
    El codigo SINLI de cada proveedor, sacado de los ficheros que nos manda.

    `proveedores.codigo_sinli` esta vacio en todos (09/12/2026), pero cada
    correo SINLI lleva el codigo del remitente en el asunto:
    ESFANDE<remitente>ESFANDE<destino><documento><version>FANDE. Server A
    guarda ese asunto en sinli_auditoria. Se prefiere el buzon que manda
    documentos de trabajo y, a igualdad, el que mas manda.
    """
    if not emails:
        return {}
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        marcas = ", ".join("?" for _ in emails)
        oper = ", ".join("?" for _ in _OPERATIVOS)
        db.execute_query(cur, f"""
            SELECT email_canonico, codigo,
                   SUM(CASE WHEN file_type IN ({oper}) THEN 1 ELSE 0 END) AS op,
                   COUNT(*) AS total, MAX(procesado_en) AS ultimo
            FROM (
                SELECT email_canonico, file_type, procesado_en,
                       SUBSTRING(email_asunto FROM 'ESFANDE *([A-Z0-9]{{8}}) *ESFANDE') AS codigo
                FROM sinli_auditoria
                WHERE email_canonico IN ({marcas})
            ) t
            WHERE codigo IS NOT NULL AND codigo <> ?
            GROUP BY email_canonico, codigo
            ORDER BY email_canonico, op DESC, total DESC
        """, tuple(_OPERATIVOS) + tuple(emails)
             + (os.environ.get("SINLI_CODIGO", "L0005116"),))
        out = {}
        for email, codigo, op, total, ultimo in cur.fetchall():
            out.setdefault(email, {"codigo_sinli": codigo, "ficheros": total,
                                   "ultimo": str(ultimo) if ultimo else None,
                                   "otros": []})
            if out[email]["codigo_sinli"] != codigo:
                out[email]["otros"].append(codigo)
        return out
    finally:
        conn.close()


def _proveedores(emails: list[str]) -> dict:
    if not emails:
        return {}
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        marcas = ", ".join("?" for _ in emails)
        db.execute_query(cur, f"""
            SELECT id, email_sinli, codigo_sinli, nombre
            FROM proveedores WHERE email_sinli IN ({marcas})
        """, tuple(emails))
        out = {r[1]: {"id": r[0], "email": r[1], "codigo_sinli": r[2],
                      "nombre": r[3], "codigo_de": "proveedores" if r[2] else None}
               for r in cur.fetchall()}
    finally:
        conn.close()
    faltan = [e for e in emails if not (out.get(e) or {}).get("codigo_sinli")]
    if faltan:
        for email, c in codigos_sinli(faltan).items():
            out.setdefault(email, {"id": None, "email": email, "nombre": None})
            out[email]["codigo_sinli"] = c["codigo_sinli"]
            out[email]["codigo_de"] = "asunto de sus ficheros SINLI"
    return out


def _centimos(v):
    try:
        return int(round(float(v) * 100)) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _emisor() -> dict:
    return {"codigo_sinli": os.environ.get("SINLI_CODIGO", "L0005116"),
            "email": os.environ.get("SINLI_EMAIL", "kalamo.web@gmail.com"),
            "nombre": os.environ.get("SINLI_NOMBRE", "KALAMO BOOKS")}


def _codigo(cur, hoy: date) -> str:
    """KB + AAMMDD + nn: diez caracteres, lo que cabe en el campo SINLI."""
    base = "KB" + hoy.strftime("%y%m%d")
    db.execute_query(cur, "SELECT codigo_pedido FROM pedidos WHERE codigo_pedido LIKE ?",
                     (base + "__",))
    usados = {r[0] for r in cur.fetchall()}
    for n in range(1, 100):
        if f"{base}{n:02d}" not in usados:
            return f"{base}{n:02d}"
    raise RuntimeError("mas de 99 pedidos en el dia: el codigo no cabe")


def _bolsa_abierta(cur, email: str):
    db.execute_query(cur, """
        SELECT p.id, p.codigo_pedido FROM pedidos p
        JOIN compras_pedido_extra x ON x.pedido_id = p.id
        WHERE x.proveedor_email = ? AND p.estado = 'borrador'
        ORDER BY p.id LIMIT 1
    """, (email,))
    return cur.fetchone()


def recoger(plan: dict, dry_run: bool = True) -> dict:
    """
    Suma a la bolsa de cada proveedor las ventas del plan que aun no estan en
    ninguna. Abre la bolsa si no habia. Una transaccion con cerrojo: dos
    recogidas a la vez no pueden meter la misma linea de venta.

    `plan` es la salida de compras_pedidos.plan_desde_pedidos(con_ficheros=
    False). Con dry_run se hace todo y se deshace: lo que devuelve es lo que
    pasaria, linea a linea.
    """
    ensure_schema()
    grupos = [g for g in plan.get("por_proveedor") or [] if g.get("lineas")]
    salida = {"status": "ok", "dry_run": dry_run, "enviado": False,
              "desde": plan.get("desde"), "bolsas": [], "avisos": []}
    if not grupos:
        salida["avisos"].append("Nada nuevo que recoger: todas las ventas sin "
                                "servir ya estan en alguna bolsa.")
        return _totales(salida)

    provs = _proveedores([g["proveedor_email"] for g in grupos])
    pendientes_def = {e: ("S" if e.lower() in PENDIENTES_SI else "N")
                      for e in (g["proveedor_email"] for g in grupos)}
    hoy = date.today()

    conn = db.get_connection()
    cur = conn.cursor()
    try:
        cur.execute(f"SELECT pg_advisory_xact_lock({CERROJO})")
        vivas = _vivas(cur)
        ahora = datetime.now()

        for g in grupos:
            email = g["proveedor_email"]
            prov = provs.get(email) or {}
            lineas = []
            for l in g["lineas"]:
                origen = [o for o in (l.get("origen") or [])
                          if o.get("linea_venta") not in vivas]
                if origen:
                    lineas.append({**l, "origen": origen,
                                   "unidades": sum(o["unidades"] for o in origen)})
            if not lineas:
                continue
            if not prov.get("id"):
                salida["avisos"].append(
                    f"{email}: no esta en la tabla proveedores; sus "
                    f"{len(lineas)} lineas no entran en ninguna bolsa.")
                continue

            abierta = _bolsa_abierta(cur, email)
            nueva = abierta is None
            if nueva:
                codigo = _codigo(cur, hoy)
                db.execute_query(cur, """
                    INSERT INTO pedidos (codigo_pedido, proveedor_id, tipo_pedido,
                        moneda, estado, fecha_pedido, creado_en, actualizado_en)
                    VALUES (?, ?, 'N', 'E', 'borrador', ?, ?, ?) RETURNING id
                """, (codigo, prov["id"], hoy, ahora, ahora))
                pedido_id = cur.fetchone()[0]
                db.execute_query(cur, """
                    INSERT INTO compras_pedido_extra
                        (pedido_id, proveedor_email, desde, codigo_sinli)
                    VALUES (?, ?, ?, ?)
                """, (pedido_id, email, plan.get("desde"), prov.get("codigo_sinli")))
            else:
                pedido_id, codigo = abierta
                db.execute_query(cur, "UPDATE pedidos SET actualizado_en = ? WHERE id = ?",
                                 (ahora, pedido_id))

            # Lineas que ya estan en la bolsa, por ISBN: se suman ahi.
            db.execute_query(cur, """
                SELECT isbn, id FROM lineas_pedido WHERE pedido_id = ?
            """, (pedido_id,))
            existentes = {r[0]: r[1] for r in cur.fetchall()}

            detalle, unidades = [], 0
            for l in lineas:
                if l["isbn"] in existentes:
                    linea_id = existentes[l["isbn"]]
                    db.execute_query(cur, """
                        UPDATE lineas_pedido SET cantidad = cantidad + ?
                        WHERE id = ?
                    """, (l["unidades"], linea_id))
                else:
                    db.execute_query(cur, """
                        INSERT INTO lineas_pedido (pedido_id, isbn, ean, titulo,
                            cantidad, precio_con_iva, quiere_pendientes,
                            origen_pedido, creado_en)
                        VALUES (?, ?, ?, ?, ?, ?, ?, 'C', ?) RETURNING id
                    """, (pedido_id, l["isbn"], l["isbn"],
                          (l.get("titulo") or "")[:500], l["unidades"],
                          _centimos(l.get("precio_con_iva")) or 0,
                          pendientes_def[email], ahora))
                    linea_id = cur.fetchone()[0]
                    existentes[l["isbn"]] = linea_id
                for o in l["origen"]:
                    db.execute_query(cur, """
                        INSERT INTO compras_origen
                            (pedido_id, linea_pedido_id, isbn, linea_venta,
                             venta, canal, unidades, fecha_venta)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """, (pedido_id, linea_id, l["isbn"], o["linea_venta"],
                          o.get("pedido"), o.get("canal"), o["unidades"],
                          o.get("fecha")))
                    vivas.add(o["linea_venta"])
                unidades += l["unidades"]
                detalle.append({
                    "isbn": l["isbn"], "titulo": l.get("titulo") or "",
                    "unidades": l["unidades"],
                    "precio_con_iva": l.get("precio_con_iva"),
                    "cantidad_confirmada": l.get("cantidad_confirmada"),
                    "ventas": [{"venta": o.get("pedido"), "canal": o.get("canal"),
                                "unidades": o["unidades"]} for o in l["origen"]],
                })

            salida["bolsas"].append({
                "id": pedido_id, "codigo_pedido": codigo, "nueva": nueva,
                "proveedor_email": email,
                "proveedor": prov.get("nombre") or g.get("nombre"),
                "codigo_sinli": prov.get("codigo_sinli"),
                "lineas_nuevas": len(detalle), "unidades_nuevas": unidades,
                "minimo_neto": g.get("minimo_neto"),
                "lineas": detalle,
            })

        if dry_run:
            conn.rollback()
        else:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return _totales(salida)


def _totales(salida: dict) -> dict:
    b = salida.get("bolsas") or []
    salida["bolsas_tocadas"] = len(b)
    salida["bolsas_nuevas"] = sum(1 for x in b if x.get("nueva"))
    salida["lineas"] = sum(x["lineas_nuevas"] for x in b)
    salida["unidades"] = sum(x["unidades_nuevas"] for x in b)
    return salida


def _armar_fichero(cur, pedido_id: int, transmision: int) -> dict:
    """Arma el PEDIDO v07 de lo que hay en la base. No guarda nada."""
    db.execute_query(cur, """
        SELECT p.codigo_pedido, p.fecha_pedido, x.proveedor_email, pr.nombre,
               COALESCE(NULLIF(pr.codigo_sinli, ''), x.codigo_sinli)
        FROM pedidos p
        JOIN compras_pedido_extra x ON x.pedido_id = p.id
        LEFT JOIN proveedores pr ON pr.id = p.proveedor_id
        WHERE p.id = ?
    """, (pedido_id,))
    r = cur.fetchone()
    if not r:
        raise LookupError("no existe ese pedido")
    codigo, fecha, email, nombre, codigo_sinli = r
    if not codigo_sinli:
        codigo_sinli = (codigos_sinli([email]).get(email) or {}).get("codigo_sinli")
    db.execute_query(cur, """
        SELECT isbn, ean, titulo, cantidad, precio_con_iva, quiere_pendientes,
               origen_pedido
        FROM lineas_pedido WHERE pedido_id = ? ORDER BY id
    """, (pedido_id,))
    lineas = [{"isbn": i, "ean": e, "titulo": t or "", "cantidad": c,
               "precio_con_iva": (pc / 100) if pc else None,
               "quiere_pendientes": qp, "origen": o or "C"}
              for i, e, t, c, pc, qp, o in cur.fetchall()]
    f = pedidos_sinli.construir(
        {"codigo": codigo, "tipo": "N", "fecha": fecha or date.today()},
        lineas, _emisor(),
        {"codigo_sinli": codigo_sinli or "", "email": email, "nombre": nombre or ""},
        transmision)
    f["codigo_sinli"] = codigo_sinli
    return f


def generar(pedido_id: int) -> dict:
    """
    Cierra la bolsa: numero de transmision, fichero PEDIDO v07, estado
    `generado`. A partir de aqui no cambia; lo nuevo abre otra bolsa.
    NO ENVIA NADA.
    """
    ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        cur.execute(f"SELECT pg_advisory_xact_lock({CERROJO})")
        db.execute_query(cur, "SELECT estado FROM pedidos WHERE id = ?", (pedido_id,))
        r = cur.fetchone()
        if not r:
            return {"status": "error", "message": "no existe ese pedido"}
        if r[0] != "borrador":
            return {"status": "error",
                    "message": f"esta '{r[0]}': solo se genera una bolsa abierta"}
        if _email_de(cur, pedido_id) == AZETA:
            return {"status": "error", "message":
                    "AZETA no se pide por SINLI: se comprueba y se envia por su servicio web"}
        cur.execute("SELECT nextval('sinli_transmision_seq')")
        transmision = cur.fetchone()[0]
        try:
            f = _armar_fichero(cur, pedido_id, transmision)
        except pedidos_sinli.PedidoInvalido as e:
            conn.rollback()
            return {"status": "error", "message": f"el fichero no se puede armar: {e}"}
        ahora = datetime.now()
        db.execute_query(cur, """
            UPDATE pedidos SET estado = 'generado', archivo_sinli = ?,
                   fecha_pedido = ?, actualizado_en = ?
            WHERE id = ?
        """, (f["contenido"], date.today(), ahora, pedido_id))
        db.execute_query(cur, """
            UPDATE compras_pedido_extra SET transmision = ?, fichero = ?,
                   asunto = ?, codigo_sinli = ?, generado_en = ?
            WHERE pedido_id = ?
        """, (transmision, f["nombre_fichero"], f["asunto"],
              f.get("codigo_sinli"), ahora, pedido_id))
        conn.commit()
        return {"status": "ok", "id": pedido_id, "estado": "generado",
                "transmision": transmision, "fichero": f["nombre_fichero"],
                "asunto": f["asunto"], "lineas": f["lineas_detalle"],
                "unidades": f["unidades"], "enviado": False}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def fichero(pedido_id: int) -> dict | None:
    """
    El fichero del pedido. Si esta generado, el guardado tal cual. Si es una
    bolsa abierta, una vista previa armada ahora y sin numero de transmision
    (va a 0000000: el numero se asigna al generar).
    """
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        db.execute_query(cur, """
            SELECT p.codigo_pedido, p.estado, p.archivo_sinli, x.fichero, x.asunto
            FROM pedidos p LEFT JOIN compras_pedido_extra x ON x.pedido_id = p.id
            WHERE p.id = ?
        """, (pedido_id,))
        r = cur.fetchone()
        if not r:
            return None
        codigo, estado, contenido, nombre, asunto = r
        if estado == "borrador":
            try:
                f = _armar_fichero(cur, pedido_id, 0)
            except pedidos_sinli.PedidoInvalido as e:
                return {"codigo_pedido": codigo, "estado": estado,
                        "vista_previa": True, "error": str(e)}
            return {"codigo_pedido": codigo, "estado": estado,
                    "vista_previa": True, "contenido": f["contenido"],
                    "fichero": None, "asunto": f["asunto"],
                    "codificacion": pedidos_sinli.CODIFICACION}
        return {"codigo_pedido": codigo, "estado": estado, "vista_previa": False,
                "contenido": contenido, "fichero": nombre, "asunto": asunto,
                "codificacion": pedidos_sinli.CODIFICACION}
    finally:
        conn.close()


def listar(estado: str | None = None, proveedor: str | None = None,
           limit: int = 100, con_lineas: bool = True) -> dict:
    """Los pedidos guardados. Con estado=borrador son las bolsas abiertas."""
    ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        filtros, params = [], []
        if estado:
            estados = [e.strip() for e in estado.split(",") if e.strip()]
            filtros.append(f"p.estado IN ({', '.join('?' for _ in estados)})")
            params.extend(estados)
        if proveedor:
            filtros.append("x.proveedor_email = ?")
            params.append(proveedor)
        donde = ("WHERE " + " AND ".join(filtros)) if filtros else ""
        db.execute_query(cur, f"""
            WITH l AS (
                SELECT pedido_id, COUNT(*) AS n, SUM(cantidad) AS uds,
                       SUM(cantidad * precio_con_iva) AS imp
                FROM lineas_pedido GROUP BY pedido_id
            ), o AS (
                SELECT pedido_id, MIN(fecha_venta) AS primera
                FROM compras_origen GROUP BY pedido_id
            )
            SELECT p.id, p.codigo_pedido, p.estado, p.fecha_pedido, p.notas,
                   p.enviado_en, p.creado_en, p.actualizado_en,
                   x.proveedor_email, x.transmision, x.fichero, pr.nombre,
                   COALESCE(NULLIF(pr.codigo_sinli, ''), x.codigo_sinli),
                   x.generado_en, COALESCE(l.n, 0), COALESCE(l.uds, 0),
                   COALESCE(l.imp, 0), o.primera,
                   x.azeta_pedido, x.azeta_comprobado_en, x.azeta_enviado_en,
                   x.azeta_respuesta
            FROM pedidos p
            JOIN compras_pedido_extra x ON x.pedido_id = p.id
            LEFT JOIN proveedores pr ON pr.id = p.proveedor_id
            LEFT JOIN l ON l.pedido_id = p.id
            LEFT JOIN o ON o.pedido_id = p.id
            {donde}
            ORDER BY CASE p.estado WHEN 'borrador' THEN 0 ELSE 1 END,
                     COALESCE(l.uds, 0) DESC, p.id DESC
            LIMIT ?
        """, tuple(params) + (limit,))
        pedidos = []
        for r in cur.fetchall():
            pedidos.append({
                "id": r[0], "codigo_pedido": r[1], "estado": r[2],
                "fecha_pedido": str(r[3]) if r[3] else None,
                "notas": r[4],
                "enviado_en": str(r[5]) if r[5] else None,
                "creado_en": str(r[6]) if r[6] else None,
                "actualizado_en": str(r[7]) if r[7] else None,
                "proveedor_email": r[8], "transmision": r[9],
                "fichero": r[10], "proveedor": r[11] or r[8],
                "codigo_sinli": r[12],
                "generado_en": str(r[13]) if r[13] else None,
                "num_lineas": int(r[14] or 0), "unidades": int(r[15] or 0),
                "importe_pvp": round(int(r[16] or 0) / 100, 2),
                "venta_mas_antigua": str(r[17]) if r[17] else None,
                "via": "azeta" if r[8] == AZETA else "sinli",
                "azeta_pedido": r[18] or None,
                "azeta_comprobado_en": str(r[19]) if r[19] else None,
                "azeta_enviado_en": str(r[20]) if r[20] else None,
                "azeta_resumen": _resumen_azeta(r[21]) if r[21] else None,
            })
        if con_lineas and pedidos:
            ids = [p["id"] for p in pedidos]
            marcas = ", ".join("?" for _ in ids)
            db.execute_query(cur, f"""
                SELECT l.pedido_id, l.id, l.isbn, l.titulo, l.cantidad,
                       l.precio_con_iva, l.quiere_pendientes
                FROM lineas_pedido l WHERE l.pedido_id IN ({marcas})
                ORDER BY l.id
            """, tuple(ids))
            lineas = {}
            for r in cur.fetchall():
                lineas.setdefault(r[0], []).append({
                    "id": r[1], "isbn": r[2], "titulo": r[3],
                    "cantidad": r[4],
                    "precio_con_iva": r[5] / 100 if r[5] else None,
                    "quiere_pendientes": r[6], "ventas": []})
            db.execute_query(cur, f"""
                SELECT linea_pedido_id, venta, canal, unidades, fecha_venta
                FROM compras_origen WHERE pedido_id IN ({marcas}) ORDER BY id
            """, tuple(ids))
            porlinea = {}
            for r in cur.fetchall():
                porlinea.setdefault(r[0], []).append({
                    "venta": r[1], "canal": r[2], "unidades": r[3],
                    "fecha": str(r[4]) if r[4] else None})
            for p in pedidos:
                p["lineas"] = lineas.get(p["id"], [])
                for l in p["lineas"]:
                    l["ventas"] = porlinea.get(l["id"], [])
        return {"status": "ok", "pedidos": pedidos, "total": len(pedidos)}
    finally:
        conn.close()


def quitar_linea(pedido_id: int, linea_id: int) -> dict:
    """
    Saca un libro de una bolsa abierta. Sus ventas quedan libres y volverian
    a entrar en la proxima recogida, asi que esto es para corregir, no para
    descartar: lo que no se quiera comprar se resuelve en Odoo.
    """
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        cur.execute(f"SELECT pg_advisory_xact_lock({CERROJO})")
        db.execute_query(cur, "SELECT estado FROM pedidos WHERE id = ?", (pedido_id,))
        r = cur.fetchone()
        if not r or r[0] != "borrador":
            return {"status": "error", "message": "solo se tocan bolsas abiertas"}
        db.execute_query(cur, "DELETE FROM compras_origen WHERE linea_pedido_id = ? AND pedido_id = ?",
                         (linea_id, pedido_id))
        db.execute_query(cur, "DELETE FROM lineas_pedido WHERE id = ? AND pedido_id = ?",
                         (linea_id, pedido_id))
        borradas = cur.rowcount
        db.execute_query(cur, "UPDATE pedidos SET actualizado_en = NOW() WHERE id = ?",
                         (pedido_id,))
        conn.commit()
        return {"status": "ok" if borradas else "error",
                **({} if borradas else {"message": "esa linea no es de ese pedido"})}
    finally:
        conn.close()


def anular(pedido_id: int, motivo: str = "") -> dict:
    """
    Anula una bolsa o un pedido generado que aun no ha salido. Sus lineas de
    venta quedan libres y vuelven a entrar en la proxima recogida.
    """
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        cur.execute(f"SELECT pg_advisory_xact_lock({CERROJO})")
        db.execute_query(cur, "SELECT estado FROM pedidos WHERE id = ?",
                         (pedido_id,))
        r = cur.fetchone()
        if not r:
            return {"status": "error", "message": "no existe ese pedido"}
        azeta_borrado = None
        if r[0] == "enviado" and _email_de(cur, pedido_id) == AZETA:
            db.execute_query(cur, "SELECT azeta_pedido FROM compras_pedido_extra "
                                  "WHERE pedido_id = ?", (pedido_id,))
            codigo_azeta = (cur.fetchone() or [None])[0]
            if not codigo_azeta:
                return {"status": "error", "message":
                        "AZETA no devolvio codigo de pedido: hay que anularlo con ellos"}
            import azeta_pedidos
            azeta_borrado = azeta_pedidos.anular_pedido(codigo_azeta)
            if not azeta_borrado.get("anulado"):
                return {"status": "error", "message":
                        "AZETA no lo ha anulado: " + (azeta_borrado.get("error_explicado")
                        or azeta_borrado.get("descripcion_error") or "sin motivo"),
                        "azeta": azeta_borrado}
        elif r[0] not in ("borrador", "generado"):
            return {"status": "error", "message":
                    f"esta '{r[0]}': ya ha salido, se anula con el proveedor "
                    "(documento 3A)."}
        nota = f"anulado {datetime.now():%Y-%m-%d %H:%M}" + (
            f": {motivo}" if motivo else "")
        db.execute_query(cur, """
            UPDATE pedidos SET estado = 'anulado', actualizado_en = NOW(),
                   notas = TRIM(COALESCE(notas, '') || ' ' || ?)
            WHERE id = ?
        """, (nota, pedido_id))
        conn.commit()
        return {"status": "ok", "id": pedido_id, "estado": "anulado",
                "azeta": azeta_borrado}
    finally:
        conn.close()


def conciliar(pedido_id: int) -> dict:
    """
    Pedido contra albaran: por cada linea, cuanto ha llegado de ese ISBN y
    ese proveedor desde el dia del pedido, y que dice su ultimo estado.
    """
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        db.execute_query(cur, """
            SELECT p.fecha_pedido, x.proveedor_email
            FROM pedidos p JOIN compras_pedido_extra x ON x.pedido_id = p.id
            WHERE p.id = ?
        """, (pedido_id,))
        r = cur.fetchone()
        if not r:
            return {"status": "error", "message": "no existe ese pedido"}
        fecha, email = r
        db.execute_query(cur, """
            SELECT l.isbn, l.titulo, l.cantidad,
                   COALESCE((SELECT SUM(e.cantidad) FROM sinli_envios e
                             WHERE e.isbn = l.isbn AND e.proveedor_email = ?
                               AND CAST(e.fecha_doc AS DATE) >= ?), 0),
                   (SELECT STRING_AGG(DISTINCT CAST(e.num_albaran AS TEXT), ', ')
                      FROM sinli_envios e
                     WHERE e.isbn = l.isbn AND e.proveedor_email = ?
                       AND CAST(e.fecha_doc AS DATE) >= ?),
                   (SELECT s.estado FROM sinli_estados s
                     WHERE s.isbn = l.isbn AND s.proveedor_email = ?
                     ORDER BY s.recibido_en DESC LIMIT 1)
            FROM lineas_pedido l WHERE l.pedido_id = ? ORDER BY l.id
        """, (email, fecha, email, fecha, email, pedido_id))
        lineas = []
        for isbn, titulo, pedida, llegada, albaranes, estado in cur.fetchall():
            llegada = int(llegada or 0)
            lineas.append({
                "isbn": isbn, "titulo": titulo, "pedida": pedida,
                "llegada": llegada, "falta": max(0, pedida - llegada),
                "albaranes": albaranes, "ultimo_estado": estado,
                "situacion": ("servida" if llegada >= pedida else
                              "parcial" if llegada else "pendiente"),
            })
        return {"status": "ok", "id": pedido_id, "proveedor_email": email,
                "desde": str(fecha), "lineas": lineas,
                "servidas": sum(1 for l in lineas if l["situacion"] == "servida"),
                "pendientes": sum(1 for l in lineas if l["situacion"] != "servida")}
    finally:
        conn.close()



# ─── AZETA: servicio web en vez de SINLI ─────────────────────────────────────
#
# AZETA es el unico proveedor al que no se le manda fichero: se le pide por su
# servicio web (azeta_pedidos.pedido), al almacen de Burriana. El ciclo:
#
#   comprobar  modo pruebas. AZETA dice, linea a linea, cuanto reservaria,
#              cuanto quedaria pendiente y a que precio. No registra nada.
#   enviar     el pedido de verdad. Necesita AZETA_WS_REAL=1. El numero de
#              transaccion es nuestro codigo de pedido y AZETA no admite dos
#              pedidos con el mismo numero: no se puede pedir dos veces.
#   anular     borrarPedido en AZETA, solo hasta que entra en preparacion.
#
# Por debajo de 150 EUR netos AZETA no lo sirve: lo acumula en su lado hasta
# llegar. Forzar el envio cuesta 4,50 EUR y aqui no se hace.

AZETA = "info@azetadistribuciones.es"
MINIMO_AZETA = 150.0


def _email_de(cur, pedido_id: int):
    db.execute_query(cur, "SELECT proveedor_email FROM compras_pedido_extra "
                          "WHERE pedido_id = ?", (pedido_id,))
    r = cur.fetchone()
    return r[0] if r else None


def _lineas_azeta(cur, pedido_id: int) -> list[dict]:
    db.execute_query(cur, """
        SELECT id, COALESCE(NULLIF(ean, ''), isbn), cantidad, quiere_pendientes
        FROM lineas_pedido WHERE pedido_id = ? ORDER BY id
    """, (pedido_id,))
    return [{"id": i, "ean": e, "cantidad": c,
             "dejar_pendientes": "S" if (qp or "N").upper() == "S" else "N"}
            for i, e, c, qp in cur.fetchall()]


def _num(v) -> int:
    try:
        return int(str(v).strip() or 0)
    except (TypeError, ValueError):
        return 0


def _resumen_azeta(resp) -> dict | None:
    """Lo que importa de la respuesta de AZETA, en euros y unidades."""
    if isinstance(resp, str):
        try:
            resp = json.loads(resp)
        except ValueError:
            return None
    if not isinstance(resp, dict):
        return None
    reservadas = pendientes = errores = 0
    neto = 0.0
    for l in resp.get("lineas") or []:
        r, p = _num(l.get("cantidad_reservada")), _num(l.get("cantidad_pendiente"))
        reservadas += r
        pendientes += p
        if l.get("codigo_error"):
            errores += 1
        precio = _num(l.get("precio_siva")) / 100
        dto = _num(l.get("descuento")) / 10000
        neto += precio * (1 - dto) * (r + p)
    neto = round(neto, 2)
    return {"reservadas": reservadas, "pendientes": pendientes,
            "lineas_con_error": errores, "neto_sin_iva": neto,
            "llega_al_minimo": neto >= MINIMO_AZETA, "minimo": MINIMO_AZETA,
            "era_prueba": bool(resp.get("era_prueba")),
            "codigo_error": resp.get("codigo_error") or "",
            "error": resp.get("error_explicado") or resp.get("descripcion_error") or ""}


def _guardar_respuesta(cur, pedido_id: int, resp: dict, campo_fecha: str):
    db.execute_query(cur, f"""
        UPDATE compras_pedido_extra
        SET azeta_respuesta = ?, {campo_fecha} = NOW()
        WHERE pedido_id = ?
    """, (json.dumps(resp, ensure_ascii=False, default=str), pedido_id))


def _cargar_bolsa_azeta(cur, pedido_id: int):
    db.execute_query(cur, """
        SELECT p.estado, p.codigo_pedido, x.proveedor_email
        FROM pedidos p JOIN compras_pedido_extra x ON x.pedido_id = p.id
        WHERE p.id = ?
    """, (pedido_id,))
    r = cur.fetchone()
    if not r:
        return None, {"status": "error", "message": "no existe ese pedido"}
    estado, codigo, email = r
    if email != AZETA:
        return None, {"status": "error", "message":
                      "solo los pedidos de AZETA van por su servicio web"}
    if estado != "borrador":
        return None, {"status": "error", "message":
                      f"esta '{estado}': solo se manda una bolsa abierta"}
    lineas = _lineas_azeta(cur, pedido_id)
    if not lineas:
        return None, {"status": "error", "message": "la bolsa esta vacia"}
    return (codigo, lineas), None


def comprobar_azeta(pedido_id: int) -> dict:
    """Modo pruebas: que reservaria AZETA, que quedaria pendiente y a que precio."""
    import azeta_pedidos
    ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        datos, error = _cargar_bolsa_azeta(cur, pedido_id)
        if error:
            return error
        codigo, lineas = datos
        resp = azeta_pedidos.pedido(lineas, numero_transaccion=codigo,
                                    modo_pruebas=True)
        _guardar_respuesta(cur, pedido_id, resp, "azeta_comprobado_en")
        conn.commit()
        return {"status": "ok", "id": pedido_id, "prueba": True,
                "resumen": _resumen_azeta(resp), "respuesta": resp,
                "envio_real_activado": azeta_pedidos.REAL_PERMITIDO}
    except azeta_pedidos.AzetaError as e:
        conn.rollback()
        return {"status": "error", "message": f"AZETA: {e}"}
    finally:
        conn.close()


def enviar_azeta(pedido_id: int) -> dict:
    """
    El pedido de verdad. Pasa a `enviado` solo si AZETA lo acepta. El numero
    de transaccion es el codigo de la bolsa: si algo falla a medias y se
    reintenta, AZETA rechaza el duplicado en vez de comprar dos veces.
    """
    import azeta_pedidos
    if not azeta_pedidos.REAL_PERMITIDO:
        return {"status": "error", "message":
                "el envio real a AZETA esta desactivado (AZETA_WS_REAL)"}
    ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        cur.execute(f"SELECT pg_advisory_xact_lock({CERROJO})")
        datos, error = _cargar_bolsa_azeta(cur, pedido_id)
        if error:
            return error
        codigo, lineas = datos
        try:
            resp = azeta_pedidos.pedido(lineas, numero_transaccion=codigo,
                                        modo_pruebas=False)
        except azeta_pedidos.AzetaError as e:
            conn.rollback()
            return {"status": "error", "message": f"AZETA: {e}"}
        _guardar_respuesta(cur, pedido_id, resp, "azeta_comprobado_en")
        if resp.get("codigo_error"):
            conn.commit()
            return {"status": "error", "message": "AZETA no lo ha aceptado: " + (
                resp.get("error_explicado") or resp.get("descripcion_error")
                or resp["codigo_error"]), "respuesta": resp}
        db.execute_query(cur, """
            UPDATE pedidos SET estado = 'enviado', enviado_en = NOW(),
                   fecha_pedido = ?, actualizado_en = NOW()
            WHERE id = ?
        """, (date.today(), pedido_id))
        db.execute_query(cur, """
            UPDATE compras_pedido_extra
            SET azeta_pedido = ?, azeta_enviado_en = NOW()
            WHERE pedido_id = ?
        """, (resp.get("pedido_azeta") or None, pedido_id))
        conn.commit()
        return {"status": "ok", "id": pedido_id, "estado": "enviado",
                "pedido_azeta": resp.get("pedido_azeta"),
                "resumen": _resumen_azeta(resp), "respuesta": resp}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def seguimiento(pedido_id: int) -> dict:
    """
    Por linea: lo pedido, lo que AZETA reservo o dejo pendiente (si es AZETA)
    y lo que ha llegado en albaranes. Sirve para cualquier proveedor.
    """
    base = conciliar(pedido_id)
    if base.get("status") != "ok":
        return base
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        db.execute_query(cur, """
            SELECT p.estado, p.codigo_pedido, p.enviado_en, x.azeta_pedido,
                   x.azeta_respuesta, x.azeta_enviado_en
            FROM pedidos p JOIN compras_pedido_extra x ON x.pedido_id = p.id
            WHERE p.id = ?
        """, (pedido_id,))
        estado, codigo, enviado_en, azeta_pedido, resp, azeta_enviado = cur.fetchone()
        db.execute_query(cur, "SELECT id, isbn FROM lineas_pedido WHERE pedido_id = ? "
                              "ORDER BY id", (pedido_id,))
        ids = [r[0] for r in cur.fetchall()]
    finally:
        conn.close()
    if isinstance(resp, str):
        resp = json.loads(resp)
    por_id = {str(l.get("id_linea_pedido")): l for l in (resp or {}).get("lineas") or []}
    for lid, l in zip(ids, base["lineas"]):
        a = por_id.get(str(lid))
        if a is not None:
            l["reservada"] = _num(a.get("cantidad_reservada"))
            l["pendiente_proveedor"] = _num(a.get("cantidad_pendiente"))
            l["precio_sin_iva"] = _num(a.get("precio_siva")) / 100
            l["descuento"] = _num(a.get("descuento")) / 100
            l["error_proveedor"] = a.get("error_explicado") or None
            l["nueva_edicion"] = a.get("ean_nueva_edicion") or None
            sin = l["pedida"] - l["reservada"] - l["pendiente_proveedor"]
            l["sin_stock"] = max(0, sin)
    base.update({"estado": estado, "codigo_pedido": codigo,
                 "enviado_en": str(enviado_en) if enviado_en else None,
                 "azeta_pedido": azeta_pedido,
                 "azeta_enviado_en": str(azeta_enviado) if azeta_enviado else None,
                 "azeta_resumen": _resumen_azeta(resp) if resp else None})
    return base



# ─── Ventas una a una ────────────────────────────────────────────────────────
#
# La vista por venta de Odoo: cada linea vendida, en que situacion esta y en
# que bolsa. Junta tres fuentes:
#   - compras_origen: lo que ya esta en una bolsa (y en que estado),
#   - el plan de recogida: lo vendido que aun no esta en ninguna,
#   - sinli_envios: si ya ha llegado al almacen en un albaran.

_SITUACION = {"borrador": "bolsa", "generado": "generado", "enviado": "enviado",
              "confirmado": "enviado", "servido_parcial": "enviado",
              "servido": "llegado"}


def ventas(plan: dict | None = None, limit: int = 2000) -> dict:
    """
    Cada linea de venta y su situacion. `plan` es la salida de
    compras_pedidos.plan_desde_pedidos(con_ficheros=False): si viene, se
    añaden las ventas que aun no estan en ninguna bolsa.
    """
    ensure_schema()
    marcas = ", ".join("?" for _ in VIVOS)
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        db.execute_query(cur, f"""
            SELECT o.linea_venta, o.venta, o.canal, o.fecha_venta, o.isbn,
                   o.unidades, l.titulo, l.precio_con_iva, p.id, p.codigo_pedido,
                   p.estado, x.proveedor_email, pr.nombre, p.fecha_pedido,
                   p.enviado_en, x.generado_en,
                   COALESCE((SELECT SUM(e.cantidad) FROM sinli_envios e
                             WHERE e.isbn = o.isbn AND e.proveedor_email = x.proveedor_email
                               AND CAST(e.fecha_doc AS DATE) >= CAST(o.fecha_venta AS DATE)), 0),
                   (SELECT MAX(CAST(e.num_albaran AS TEXT)) FROM sinli_envios e
                     WHERE e.isbn = o.isbn AND e.proveedor_email = x.proveedor_email
                       AND CAST(e.fecha_doc AS DATE) >= CAST(o.fecha_venta AS DATE))
            FROM compras_origen o
            JOIN pedidos p ON p.id = o.pedido_id
            JOIN compras_pedido_extra x ON x.pedido_id = p.id
            LEFT JOIN lineas_pedido l ON l.id = o.linea_pedido_id
            LEFT JOIN proveedores pr ON pr.id = p.proveedor_id
            WHERE p.estado IN ({marcas})
            ORDER BY o.fecha_venta DESC NULLS LAST, o.id DESC
            LIMIT ?
        """, VIVOS + (limit,))
        filas = []
        for (lv, venta, canal, fecha, isbn, uds, titulo, pvp, pid, codigo, estado,
             email, nombre, fped, env, gen, llegada, albaran) in cur.fetchall():
            situacion = _SITUACION.get(estado, "bolsa")
            if int(llegada or 0) >= int(uds or 0) and estado != "borrador":
                situacion = "llegado"
            filas.append({
                "linea_venta": lv, "venta": venta, "canal": canal,
                "fecha": str(fecha) if fecha else None, "isbn": isbn,
                "titulo": titulo, "unidades": uds,
                "precio_con_iva": (pvp / 100) if pvp else None,
                "situacion": situacion, "pedido_id": pid, "bolsa": codigo,
                "estado_bolsa": estado, "proveedor_email": email,
                "proveedor": nombre or email,
                "via": "azeta" if email == AZETA else "sinli",
                "generado_en": str(gen) if gen else None,
                "enviado_en": str(env) if env else None,
                "llegada": int(llegada or 0), "albaran": albaran,
            })
    finally:
        conn.close()

    if plan:
        vistas = {f["linea_venta"] for f in filas}
        for g in plan.get("por_proveedor") or []:
            for l in g.get("lineas") or []:
                for o in l.get("origen") or []:
                    if o.get("linea_venta") in vistas:
                        continue
                    filas.append({
                        "linea_venta": o.get("linea_venta"), "venta": o.get("pedido"),
                        "canal": o.get("canal"), "fecha": o.get("fecha"),
                        "isbn": l["isbn"], "titulo": l.get("titulo") or o.get("titulo"),
                        "unidades": o.get("unidades"),
                        "precio_con_iva": l.get("precio_con_iva"),
                        "situacion": "nueva", "pedido_id": None, "bolsa": None,
                        "proveedor_email": g.get("proveedor_email"),
                        "proveedor": g.get("nombre") or g.get("proveedor_email"),
                        "via": "azeta" if g.get("proveedor_email") == AZETA else "sinli"})
        a_comprar = {g["isbn"]: g for g in plan.get("a_comprar") or []}
        for s in plan.get("sin_salida") or []:
            for o in (a_comprar.get(s["isbn"]) or {}).get("origen") or []:
                filas.append({
                    "linea_venta": o.get("linea_venta"), "venta": o.get("pedido"),
                    "canal": o.get("canal"), "fecha": o.get("fecha"),
                    "isbn": s["isbn"], "titulo": o.get("titulo"),
                    "unidades": o.get("unidades"), "situacion": "sin",
                    "pedido_id": None, "bolsa": None, "proveedor_email": None,
                    "proveedor": None})
        for a in plan.get("apartados_sin_isbn") or []:
            filas.append({
                "linea_venta": a.get("linea_venta"), "venta": a.get("pedido"),
                "canal": a.get("canal"), "fecha": a.get("fecha"),
                "isbn": a.get("sku"), "titulo": a.get("titulo"),
                "unidades": a.get("unidades"), "situacion": "noisbn",
                "pedido_id": None, "bolsa": None, "proveedor_email": None,
                "proveedor": None})

    filas.sort(key=lambda f: str(f.get("fecha") or ""), reverse=True)
    cuenta: dict[str, int] = {}
    for f in filas:
        cuenta[f["situacion"]] = cuenta.get(f["situacion"], 0) + 1
    return {"status": "ok", "ventas": filas, "total": len(filas),
            "por_situacion": cuenta,
            "desde": (plan or {}).get("desde")}


def asignar(linea_venta: int, proveedor_email: str, venta: dict | None = None,
            pendiente: bool = False) -> dict:
    """
    Mete una linea de venta en la bolsa abierta de ese proveedor (la abre si
    no hay). Si ya estaba en otra bolsa ABIERTA la mueve; si su bolsa ya se
    genero o se envio, no se toca: eso se corrige con el proveedor.

    `venta`: {venta, canal, fecha, isbn, titulo, unidades, precio_con_iva}
    para las que aun no estan en ninguna bolsa (vienen del plan).
    `pendiente`: pedirla con pendiente aunque el proveedor no tenga stock.
    """
    ensure_schema()
    provs = _proveedores([proveedor_email])
    prov = provs.get(proveedor_email) or {}
    if not prov.get("id"):
        return {"status": "error", "message":
                f"{proveedor_email} no esta en la tabla de proveedores"}
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        cur.execute(f"SELECT pg_advisory_xact_lock({CERROJO})")
        # Donde esta ahora
        marcas = ", ".join("?" for _ in VIVOS)
        db.execute_query(cur, f"""
            SELECT o.id, o.pedido_id, o.linea_pedido_id, o.isbn, o.unidades,
                   o.venta, o.canal, o.fecha_venta, p.estado, x.proveedor_email,
                   l.titulo, l.precio_con_iva
            FROM compras_origen o
            JOIN pedidos p ON p.id = o.pedido_id
            JOIN compras_pedido_extra x ON x.pedido_id = p.id
            LEFT JOIN lineas_pedido l ON l.id = o.linea_pedido_id
            WHERE o.linea_venta = ? AND p.estado IN ({marcas})
        """, (linea_venta,) + VIVOS)
        actual = cur.fetchone()
        movida_de = None
        if actual:
            (oid, pid_old, lid_old, isbn, uds, nventa, canal, fecha, est,
             email_old, titulo, pvp_c) = actual
            if email_old == proveedor_email:
                return {"status": "ok", "sin_cambios": True,
                        "message": "ya esta en la bolsa de ese proveedor"}
            if est != "borrador":
                return {"status": "error", "message":
                        f"su bolsa ya esta '{est}': no se mueve desde aqui"}
            # Sale de la bolsa vieja
            db.execute_query(cur, "DELETE FROM compras_origen WHERE id = ?", (oid,))
            # La tabla no admite cantidad 0 ni un instante: si no queda nada
            # de esa linea se borra, si no se resta.
            db.execute_query(cur, "SELECT cantidad FROM lineas_pedido WHERE id = ?", (lid_old,))
            resto = int((cur.fetchone() or [0])[0] or 0) - int(uds or 0)
            if resto > 0:
                db.execute_query(cur, "UPDATE lineas_pedido SET cantidad = ? WHERE id = ?",
                                 (resto, lid_old))
            else:
                db.execute_query(cur, "DELETE FROM lineas_pedido WHERE id = ?", (lid_old,))
            db.execute_query(cur, "UPDATE pedidos SET actualizado_en = NOW() WHERE id = ?",
                             (pid_old,))
            movida_de = email_old
            pvp = (pvp_c / 100) if pvp_c else None
        else:
            if not venta or not venta.get("isbn"):
                return {"status": "error", "message":
                        "esa venta no esta en ninguna bolsa y no llegan sus datos"}
            isbn = str(venta["isbn"]).strip()
            uds = int(venta.get("unidades") or 1)
            nventa, canal = venta.get("venta"), venta.get("canal")
            fecha, titulo = venta.get("fecha"), venta.get("titulo")
            pvp = venta.get("precio_con_iva")

        # Entra en la bolsa nueva
        abierta = _bolsa_abierta(cur, proveedor_email)
        ahora, hoy = datetime.now(), date.today()
        if abierta is None:
            codigo = _codigo(cur, hoy)
            db.execute_query(cur, """
                INSERT INTO pedidos (codigo_pedido, proveedor_id, tipo_pedido,
                    moneda, estado, fecha_pedido, creado_en, actualizado_en)
                VALUES (?, ?, 'N', 'E', 'borrador', ?, ?, ?) RETURNING id
            """, (codigo, prov["id"], hoy, ahora, ahora))
            pedido_id = cur.fetchone()[0]
            db.execute_query(cur, """
                INSERT INTO compras_pedido_extra (pedido_id, proveedor_email, codigo_sinli)
                VALUES (?, ?, ?)
            """, (pedido_id, proveedor_email, prov.get("codigo_sinli")))
        else:
            pedido_id, codigo = abierta
        quiere = "S" if (pendiente or proveedor_email.lower() in PENDIENTES_SI) else "N"
        db.execute_query(cur, "SELECT id FROM lineas_pedido WHERE pedido_id = ? AND isbn = ?",
                         (pedido_id, isbn))
        r = cur.fetchone()
        if r:
            linea_id = r[0]
            db.execute_query(cur, """
                UPDATE lineas_pedido SET cantidad = cantidad + ?,
                       quiere_pendientes = CASE WHEN ? = 'S' THEN 'S' ELSE quiere_pendientes END
                WHERE id = ?
            """, (uds, quiere, linea_id))
        else:
            db.execute_query(cur, """
                INSERT INTO lineas_pedido (pedido_id, isbn, ean, titulo, cantidad,
                    precio_con_iva, quiere_pendientes, origen_pedido, creado_en)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'C', ?) RETURNING id
            """, (pedido_id, isbn, isbn, (titulo or "")[:500], uds,
                  _centimos(pvp) or 0, quiere, ahora))
            linea_id = cur.fetchone()[0]
        db.execute_query(cur, """
            INSERT INTO compras_origen (pedido_id, linea_pedido_id, isbn,
                linea_venta, venta, canal, unidades, fecha_venta)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (pedido_id, linea_id, isbn, linea_venta, nventa, canal, uds, fecha))
        db.execute_query(cur, "UPDATE pedidos SET actualizado_en = NOW() WHERE id = ?",
                         (pedido_id,))
        conn.commit()
        return {"status": "ok", "pedido_id": pedido_id, "bolsa": codigo,
                "proveedor": prov.get("nombre") or proveedor_email,
                "movida_de": movida_de, "pendiente": quiere == "S"}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ─── Excel para revisar a mano ───────────────────────────────────────────────

_CABECERA = ["ISBN", "Título", "Uds", "PVP", "Importe", "Pendientes",
             "Ventas de origen", "Canales"]


def _hoja(ws, bolsa: dict):
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    burdeos = PatternFill("solid", fgColor="6E1A1A")
    ws.append([bolsa["proveedor"]])
    ws["A1"].font = Font(bold=True, size=14)
    ws.append([f"Bolsa {bolsa['codigo_pedido']} · {bolsa['estado']} · "
               f"{'servicio web de AZETA' if bolsa.get('via') == 'azeta' else 'SINLI ' + (bolsa.get('codigo_sinli') or '-')}"
               f" · {bolsa['proveedor_email']}"])
    ws["A2"].font = Font(color="6F5A50")
    ws.append([])
    ws.append(_CABECERA)
    for c in ws[4]:
        c.font = Font(bold=True, color="F8ECE2")
        c.fill = burdeos
        c.alignment = Alignment(vertical="center")
    for l in bolsa.get("lineas") or []:
        pvp = l.get("precio_con_iva")
        ventas_ = l.get("ventas") or []
        ws.append([
            l["isbn"], l.get("titulo") or "", l["cantidad"], pvp,
            None, "Sí" if (l.get("quiere_pendientes") or "N").upper() == "S" else "No",
            ", ".join(v["venta"] for v in ventas_ if v.get("venta")),
            ", ".join(sorted({v.get("canal") or "" for v in ventas_} - {""})),
        ])
        f = ws.max_row
        ws.cell(f, 1).number_format = "@"
        ws.cell(f, 4).number_format = '#,##0.00 "€"'
        ws.cell(f, 5).value = f"=C{f}*D{f}"
        ws.cell(f, 5).number_format = '#,##0.00 "€"'
    ultima = ws.max_row
    ws.append([])
    ws.append(["Total", "", f"=SUM(C5:C{ultima})", "", f"=SUM(E5:E{ultima})"])
    t = ws.max_row
    for c in ws[t]:
        c.font = Font(bold=True)
    ws.cell(t, 5).number_format = '#,##0.00 "€"'
    for i, ancho in enumerate([16, 60, 7, 11, 12, 11, 40, 22], start=1):
        ws.column_dimensions[get_column_letter(i)].width = ancho
    ws.freeze_panes = "A5"
    ws.auto_filter.ref = f"A4:H{ultima}"


def _nombre_hoja(nombre: str, usados: set) -> str:
    base = "".join(c for c in (nombre or "Proveedor") if c not in '[]:*?/\\')[:28].strip() or "Proveedor"
    n, i = base, 2
    while n.lower() in usados:
        n, i = f"{base[:25]} {i}", i + 1
    usados.add(n.lower())
    return n


def excel(pedido_id: int | None = None, estados: str = "borrador,generado") -> tuple[bytes, str]:
    """Un .xlsx: de una bolsa, o de todas con una hoja por proveedor."""
    from io import BytesIO
    from openpyxl import Workbook
    if pedido_id:
        datos = [p for p in listar(limit=1000, con_lineas=True)["pedidos"] if p["id"] == pedido_id]
        if not datos:
            raise LookupError("no existe ese pedido")
    else:
        datos = listar(estado=estados, limit=1000, con_lineas=True)["pedidos"]
    wb = Workbook()
    wb.remove(wb.active)
    usados: set = set()
    if not pedido_id:
        ws = wb.create_sheet("Resumen")
        ws.append(["Proveedor", "Bolsa", "Estado", "Títulos", "Uds", "Importe PVP"])
        for p in datos:
            ws.append([p["proveedor"], p["codigo_pedido"], p["estado"],
                       p["num_lineas"], p["unidades"], p["importe_pvp"]])
            ws.cell(ws.max_row, 6).number_format = '#,##0.00 "€"'
        from openpyxl.styles import Font
        for c in ws[1]:
            c.font = Font(bold=True)
        for col, ancho in zip("ABCDEF", [38, 14, 11, 9, 7, 13]):
            ws.column_dimensions[col].width = ancho
        usados.add("resumen")
    for p in datos:
        _hoja(wb.create_sheet(_nombre_hoja(p["proveedor"], usados)), p)
    buf = BytesIO()
    wb.save(buf)
    hoy = date.today().strftime("%Y%m%d")
    if pedido_id:
        import re as _re
        prov = _re.sub(r"[^A-Za-z0-9]+", "_", (datos[0]["proveedor"] or "").split(",")[0]).strip("_")
        nombre = f"Pedido_{datos[0]['codigo_pedido']}_{prov}.xlsx"
    else:
        nombre = f"Pedidos_Kalamo_{hoy}.xlsx"
    return buf.getvalue(), nombre
