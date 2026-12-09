"""
Lo que pedimos a los proveedores, guardado.

Hasta aqui sabiamos todo de lo que nos mandan (albaranes, facturas, estados)
y nada de lo que pedimos: `compras_pedidos` armaba los ficheros y no dejaba
rastro. Este modulo escribe cada pedido en `pedidos` + `lineas_pedido`, las
tablas del PEDIDO v07 que llevaban meses vacias esperando al emisor.

Con eso salen cuatro cosas que no existian:

1. IDEMPOTENCIA. Cada linea de pedido a proveedor guarda de que lineas de
   venta de Odoo sale (`compras_origen`). Una linea de venta con pedido vivo
   no vuelve a entrar en el plan aunque el proceso corra diez veces.
2. LA BOLSA. Los pedidos en `borrador` por proveedor son lo que el panel
   pinta como columnas con tarjetas.
3. CONCILIACION pedido <-> albaran (punto 6 del acta): por ISBN y proveedor
   contra `sinli_envios`.
4. EL NUMERO DE TRANSMISION SINLI sale de una secuencia de la base y no del
   indice del lote, que se reiniciaba cada dia y repetia numeros.

`pedidos` y `lineas_pedido` son de supabase_admin: se puede INSERT/UPDATE
pero NO ALTER. Lo que falta en ellas (el enlace con la venta, el email del
proveedor, la transmision) va en tablas propias, como la pausa de
proveedores.

NO ENVIA NADA. Un pedido nace en `borrador` con su fichero SINLI dentro.
Pasar a `enviado` sera cosa del emisor cuando exista.
"""
import json
import os
from datetime import date, datetime

import db
import pedidos_sinli

ESTADOS = ("borrador", "enviado", "confirmado", "servido_parcial",
           "servido", "anulado")
VIVOS = ("borrador", "enviado", "confirmado", "servido_parcial")

# Proveedores a los que se les pide que guarden pendientes (S en la linea).
# Vacio = a nadie, que es lo que hacia el codigo hasta hoy. La lista la
# decide Kalamo, no el codigo: el documento 09 propone sin pendientes solo
# AZETA, Disbook, Anaya y Penguin, pero no esta confirmado.
PENDIENTES_SI = {e.strip().lower() for e in
                 os.environ.get("COMPRAS_PENDIENTES_SI", "").split(",")
                 if e.strip()}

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
    "CREATE INDEX IF NOT EXISTS compras_origen_venta ON compras_origen (linea_venta)",
    "CREATE INDEX IF NOT EXISTS compras_origen_pedido ON compras_origen (pedido_id)",
    "CREATE SEQUENCE IF NOT EXISTS sinli_transmision_seq START 1",
)

_schema_ok = False
_ids_con_defecto: dict[str, bool] = {}


def ensure_schema():
    global _schema_ok
    if _schema_ok:
        return
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        for sql in _DDL:
            cur.execute(sql)
        for t in ("pedidos", "lineas_pedido"):
            db.execute_query(cur, """
                SELECT column_default FROM information_schema.columns
                WHERE table_name = ? AND column_name = 'id'
            """, (t,))
            r = cur.fetchone()
            _ids_con_defecto[t] = bool(r and r[0])
        conn.commit()
        _schema_ok = True
    finally:
        conn.close()


def esquema() -> dict:
    """Columnas, defectos y restricciones reales de las dos tablas."""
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


def ya_pedidas() -> set:
    """Lineas de venta de Odoo que ya tienen un pedido a proveedor vivo."""
    ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        marcas = ", ".join("?" for _ in VIVOS)
        db.execute_query(cur, f"""
            SELECT DISTINCT o.linea_venta
            FROM compras_origen o JOIN pedidos p ON p.id = o.pedido_id
            WHERE p.estado IN ({marcas})
        """, VIVOS)
        return {r[0] for r in cur.fetchall()}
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


def _siguiente_id(cur, tabla: str) -> int | None:
    """Solo si la tabla no trae secuencia propia en el id."""
    if _ids_con_defecto.get(tabla, True):
        return None
    db.execute_query(cur, f"SELECT COALESCE(MAX(id), 0) + 1 FROM {tabla}")
    return cur.fetchone()[0]


def _codigo(cur, hoy: date) -> str:
    """KB + AAMMDD + nn: diez caracteres, lo que cabe en el campo SINLI."""
    base = "KB" + hoy.strftime("%y%m%d")
    db.execute_query(cur, """
        SELECT COUNT(*) FROM pedidos WHERE codigo_pedido LIKE ?
    """, (base + "__",))
    n = cur.fetchone()[0] + 1
    if n > 99:
        raise RuntimeError("mas de 99 pedidos en el dia: el codigo no cabe")
    return f"{base}{n:02d}"


def registrar(plan: dict, dry_run: bool = True) -> dict:
    """
    Guarda como pedido en `borrador` cada grupo de `plan["por_proveedor"]`.

    `plan` es la salida de compras_pedidos.plan_desde_pedidos(con_ficheros=
    False). Todo va en una sola transaccion con cerrojo: o se guardan todos
    los pedidos del plan o ninguno, y dos ejecuciones a la vez no pueden
    pedir la misma linea de venta.
    """
    ensure_schema()
    grupos = [g for g in plan.get("por_proveedor") or [] if g.get("lineas")]
    salida = {"status": "ok", "dry_run": dry_run, "enviado": False,
              "desde": plan.get("desde"), "pedidos": [], "avisos": []}
    if not grupos:
        salida["avisos"].append("Nada que pedir: no hay ventas nuevas sin pedido.")
        return salida

    provs = _proveedores([g["proveedor_email"] for g in grupos])
    emisor = {"codigo_sinli": os.environ.get("SINLI_CODIGO", "L0005116"),
              "email": os.environ.get("SINLI_EMAIL", "kalamo.web@gmail.com"),
              "nombre": os.environ.get("SINLI_NOMBRE", "KALAMO BOOKS")}
    hoy = date.today()

    conn = db.get_connection()
    cur = conn.cursor()
    try:
        # Un solo registrador a la vez. Se suelta solo al cerrar la transaccion.
        cur.execute("SELECT pg_advisory_xact_lock(7151116)")
        vivas = set()
        marcas = ", ".join("?" for _ in VIVOS)
        db.execute_query(cur, f"""
            SELECT DISTINCT o.linea_venta FROM compras_origen o
            JOIN pedidos p ON p.id = o.pedido_id WHERE p.estado IN ({marcas})
        """, VIVOS)
        vivas = {r[0] for r in cur.fetchall()}

        for g in grupos:
            email = g["proveedor_email"]
            prov = provs.get(email) or {}
            lineas = []
            for l in g["lineas"]:
                origen = [o for o in (l.get("origen") or [])
                          if o.get("linea_venta") not in vivas]
                if not origen:
                    continue
                lineas.append({**l, "origen": origen,
                               "unidades": sum(o["unidades"] for o in origen)})
            if not lineas:
                continue
            if not prov.get("id"):
                # proveedor_id es NOT NULL y apuntar a otro seria mentir.
                salida["avisos"].append(
                    f"{email}: no esta en la tabla proveedores; sus "
                    f"{len(lineas)} lineas no se guardan como pedido.")
                continue

            codigo = _codigo(cur, hoy)
            if dry_run:
                # nextval no se deshace con el rollback: en simulacro se mira
                # cual tocaria sin gastar el numero.
                cur.execute("SELECT last_value, is_called FROM sinli_transmision_seq")
                ultimo, usado = cur.fetchone()
                simuladas = sum(1 for _ in salida["pedidos"])
                transmision = (ultimo + 1 if usado else ultimo) + simuladas
            else:
                cur.execute("SELECT nextval('sinli_transmision_seq')")
                transmision = cur.fetchone()[0]
            pendientes = "S" if email.lower() in PENDIENTES_SI else "N"

            fichero, error = None, None
            if prov.get("codigo_sinli"):
                try:
                    f = pedidos_sinli.construir(
                        {"codigo": codigo, "tipo": "N", "fecha": hoy},
                        [{"isbn": l["isbn"], "titulo": l.get("titulo") or "",
                          "cantidad": l["unidades"], "origen": "C",
                          "quiere_pendientes": pendientes}
                         for l in lineas],
                        emisor,
                        {"codigo_sinli": prov["codigo_sinli"],
                         "email": prov.get("email") or email,
                         "nombre": prov.get("nombre") or g.get("nombre") or ""},
                        transmision)
                    fichero = f
                except Exception as e:
                    error = f"{type(e).__name__}: {e}"[:300]
            else:
                error = ("sin codigo_sinli en proveedores: el pedido queda "
                         "guardado pero no hay fichero SINLI que mandarle")

            pid = _siguiente_id(cur, "pedidos")
            cols = ["codigo_pedido", "proveedor_id", "tipo_pedido", "moneda",
                    "estado", "fecha_pedido", "notas", "archivo_sinli",
                    "creado_en", "actualizado_en"]
            vals = [codigo, prov.get("id"), "N", "E", "borrador", hoy,
                    error, fichero["contenido"] if fichero else None,
                    datetime.now(), datetime.now()]
            if pid is not None:
                cols.insert(0, "id")
                vals.insert(0, pid)
            db.execute_query(cur, f"""
                INSERT INTO pedidos ({", ".join(cols)})
                VALUES ({", ".join("?" for _ in cols)}) RETURNING id
            """, tuple(vals))
            pedido_id = cur.fetchone()[0]

            db.execute_query(cur, """
                INSERT INTO compras_pedido_extra
                    (pedido_id, proveedor_email, transmision, fichero, asunto,
                     desde, plan)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (pedido_id, email, transmision,
                  fichero.get("nombre_fichero") if fichero else None,
                  fichero.get("asunto") if fichero else None,
                  plan.get("desde"),
                  json.dumps({k: g.get(k) for k in (
                      "nombre", "almacen", "minimo_neto", "llega_al_minimo",
                      "falta_para_minimo", "coste_neto_conocido",
                      "importe_pvp")}, default=str)))

            unidades = 0
            for l in lineas:
                lid = _siguiente_id(cur, "lineas_pedido")
                cols = ["pedido_id", "isbn", "ean", "titulo", "cantidad",
                        "precio_con_iva", "quiere_pendientes",
                        "origen_pedido", "creado_en"]
                vals = [pedido_id, l["isbn"], l["isbn"],
                        (l.get("titulo") or "")[:500], l["unidades"],
                        _centimos(l.get("precio_con_iva")) or 0, pendientes, "C",
                        datetime.now()]
                if lid is not None:
                    cols.insert(0, "id")
                    vals.insert(0, lid)
                db.execute_query(cur, f"""
                    INSERT INTO lineas_pedido ({", ".join(cols)})
                    VALUES ({", ".join("?" for _ in cols)}) RETURNING id
                """, tuple(vals))
                linea_id = cur.fetchone()[0]
                for o in l["origen"]:
                    db.execute_query(cur, """
                        INSERT INTO compras_origen
                            (pedido_id, linea_pedido_id, isbn, linea_venta,
                             venta, canal, unidades)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, (pedido_id, linea_id, l["isbn"], o["linea_venta"],
                          o.get("pedido"), o.get("canal"), o["unidades"]))
                    vivas.add(o["linea_venta"])
                unidades += l["unidades"]

            salida["pedidos"].append({
                "id": pedido_id, "codigo_pedido": codigo,
                "proveedor_email": email,
                "proveedor": prov.get("nombre") or g.get("nombre"),
                "transmision": transmision,
                "codigo_sinli": prov.get("codigo_sinli"),
                "codigo_de": prov.get("codigo_de"),
                "fichero": fichero.get("nombre_fichero") if fichero else None,
                "lineas": len(lineas), "unidades": unidades,
                "llega_al_minimo": g.get("llega_al_minimo"),
                "falta_para_minimo": g.get("falta_para_minimo"),
                "error": error,
            })

        if dry_run:
            conn.rollback()
            salida["avisos"].append(
                "Simulacro: se ha hecho todo dentro de una transaccion y se ha "
                "deshecho. Codigos y transmisiones son los que saldrian.")
        else:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    salida["pedidos_creados"] = len(salida["pedidos"])
    salida["lineas"] = sum(p["lineas"] for p in salida["pedidos"])
    salida["unidades"] = sum(p["unidades"] for p in salida["pedidos"])
    return salida


def listar(estado: str | None = None, proveedor: str | None = None,
           limit: int = 100, con_lineas: bool = True) -> dict:
    """Los pedidos guardados. Con estado=borrador es la bolsa."""
    ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        filtros, params = [], []
        if estado:
            filtros.append("p.estado = ?")
            params.append(estado)
        if proveedor:
            filtros.append("x.proveedor_email = ?")
            params.append(proveedor)
        donde = ("WHERE " + " AND ".join(filtros)) if filtros else ""
        db.execute_query(cur, f"""
            SELECT p.id, p.codigo_pedido, p.estado, p.fecha_pedido, p.notas,
                   p.enviado_en, p.creado_en, x.proveedor_email,
                   x.transmision, x.fichero, pr.nombre, x.plan
            FROM pedidos p
            LEFT JOIN compras_pedido_extra x ON x.pedido_id = p.id
            LEFT JOIN proveedores pr ON pr.id = p.proveedor_id
            {donde}
            ORDER BY p.id DESC LIMIT ?
        """, tuple(params) + (limit,))
        pedidos = []
        for r in cur.fetchall():
            plan = r[11] if isinstance(r[11], dict) else (
                json.loads(r[11]) if r[11] else {})
            pedidos.append({
                "id": r[0], "codigo_pedido": r[1], "estado": r[2],
                "fecha_pedido": str(r[3]) if r[3] else None,
                "notas": r[4],
                "enviado_en": str(r[5]) if r[5] else None,
                "creado_en": str(r[6]) if r[6] else None,
                "proveedor_email": r[7], "transmision": r[8],
                "fichero": r[9], "proveedor": r[10] or plan.get("nombre"),
                "minimo_neto": plan.get("minimo_neto"),
                "llega_al_minimo": plan.get("llega_al_minimo"),
                "falta_para_minimo": plan.get("falta_para_minimo"),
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
                    "precio_con_iva": r[5] / 100 if r[5] is not None else None,
                    "quiere_pendientes": r[6], "ventas": []})
            db.execute_query(cur, f"""
                SELECT linea_pedido_id, venta, canal, unidades, linea_venta
                FROM compras_origen WHERE pedido_id IN ({marcas})
            """, tuple(ids))
            porlinea = {}
            for r in cur.fetchall():
                porlinea.setdefault(r[0], []).append({
                    "venta": r[1], "canal": r[2], "unidades": r[3],
                    "linea_venta": r[4]})
            for p in pedidos:
                p["lineas"] = lineas.get(p["id"], [])
                for l in p["lineas"]:
                    l["ventas"] = porlinea.get(l["id"], [])
                p["unidades"] = sum(l["cantidad"] or 0 for l in p["lineas"])
        return {"status": "ok", "pedidos": pedidos, "total": len(pedidos)}
    finally:
        conn.close()


def fichero(pedido_id: int) -> dict | None:
    """El fichero SINLI guardado de un pedido, tal cual se mandaria."""
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        db.execute_query(cur, """
            SELECT p.codigo_pedido, p.archivo_sinli, x.fichero, x.asunto
            FROM pedidos p LEFT JOIN compras_pedido_extra x ON x.pedido_id = p.id
            WHERE p.id = ?
        """, (pedido_id,))
        r = cur.fetchone()
        if not r:
            return None
        return {"codigo_pedido": r[0], "contenido": r[1], "fichero": r[2],
                "asunto": r[3]}
    finally:
        conn.close()


def anular(pedido_id: int, motivo: str = "") -> dict:
    """
    Anula un pedido que aun no ha salido. Sus lineas de venta quedan libres
    y vuelven a entrar en el siguiente plan.
    """
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        db.execute_query(cur, "SELECT estado FROM pedidos WHERE id = ?",
                         (pedido_id,))
        r = cur.fetchone()
        if not r:
            return {"status": "error", "message": "no existe ese pedido"}
        if r[0] != "borrador":
            return {"status": "error", "message":
                    f"esta '{r[0]}': solo se anula aqui un borrador. Uno "
                    "enviado se anula con el proveedor (documento 3A)."}
        nota = f"anulado {datetime.now():%Y-%m-%d %H:%M}" + (
            f": {motivo}" if motivo else "")
        db.execute_query(cur, """
            UPDATE pedidos SET estado = 'anulado', actualizado_en = NOW(),
                   notas = TRIM(COALESCE(notas, '') || ' ' || ?)
            WHERE id = ?
        """, (nota, pedido_id))
        conn.commit()
        return {"status": "ok", "id": pedido_id, "estado": "anulado"}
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
