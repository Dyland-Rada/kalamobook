"""
Publicacion en Shopify: tabla de control, importador y generador de fichas.

Hoy la tienda se alimenta a mano: alguien genera un XLSX Matrixify y lo sube.
Este modulo automatiza las tres piezas:

  1. `shopify_productos`: las 23 columnas Matrixify de lo que YA esta en la
     tienda (734.957 ISBN el 31/07/2026). Es el control de duplicados, el
     diccionario de la taxonomia real y el banco de ejemplos para la IA.
  2. Generador de fichas: la ficha tecnica sale de nuestros datos y solo los
     bloques narrativos y el SEO los escribe DeepSeek.
  3. Salidas: XLSX Matrixify para la puesta al dia (52.773 pendientes) y API
     de Shopify para el goteo diario.

Por que separadas: Shopify limita a 1.000 variantes nuevas al dia cuando la
tienda pasa de 50.000, asi que la carga grande no puede ir por API.

Spec: docs/superpowers/specs/2026-07-31-shopify-publicacion-design.md
"""
import glob
import os
import time
from datetime import datetime

import db

TABLA = "shopify_productos"

# Cabeceras Matrixify -> columna en la tabla. El orden manda: es el mismo que
# se escribe al exportar el XLSX.
COLUMNAS = [
    ("Command", "command"),
    ("Handle", "handle"),
    ("Title", "title"),
    ("Vendor", "vendor"),
    ("Type", "tipo"),
    ("Tags", "tags"),
    ("Published", "published"),
    ("Status", "status"),
    ("Body HTML", "body_html"),
    ("SEO Title", "seo_title"),
    ("SEO Description", "seo_description"),
    ("Variant SKU", "variant_sku"),
    ("Variant Barcode", "variant_barcode"),
    ("Variant Price", "variant_price"),
    ("Variant Compare At Price", "variant_compare_at_price"),
    ("Variant Inventory Qty", "variant_inventory_qty"),
    ("Variant Inventory Tracker", "variant_inventory_tracker"),
    ("Variant Grams", "variant_grams"),
    ("Variant Requires Shipping", "variant_requires_shipping"),
    ("Image Src", "image_src"),
    ("Image Alt Text", "image_alt_text"),
    ("Metafield: custom.autor [single_line_text_field]", "metafield_autor"),
    ("Metafield: custom.anio_publicacion [number_integer]", "metafield_anio"),
]
CABECERAS = [c for c, _ in COLUMNAS]

_DDL = f"""
    CREATE TABLE IF NOT EXISTS {TABLA} (
        handle TEXT PRIMARY KEY,
        command TEXT,
        title TEXT,
        vendor TEXT,
        tipo TEXT,
        tags TEXT,
        published TEXT,
        status TEXT,
        body_html TEXT,
        seo_title TEXT,
        seo_description TEXT,
        variant_sku TEXT,
        variant_barcode TEXT,
        variant_price TEXT,
        variant_compare_at_price TEXT,
        variant_inventory_qty INTEGER,
        variant_inventory_tracker TEXT,
        variant_grams INTEGER,
        variant_requires_shipping TEXT,
        image_src TEXT,
        image_alt_text TEXT,
        metafield_autor TEXT,
        metafield_anio TEXT,
        estado TEXT NOT NULL DEFAULT 'publicado',
        fichero_origen TEXT,
        subido_en TIMESTAMP,
        cargado_en TIMESTAMP,
        generado_en TIMESTAMP
    )
"""
_INDICES = (
    f"CREATE INDEX IF NOT EXISTS {TABLA}_estado_idx ON {TABLA} (estado)",
    # Para no volver a reparar lo ya reparado: reenviar la portada a un libro
    # que ya la tiene le añadiria una segunda copia.
    f"ALTER TABLE {TABLA} ADD COLUMN IF NOT EXISTS reparado_en TIMESTAMP",
)

_schema_ok = False


def ensure_schema():
    global _schema_ok
    if _schema_ok:
        return
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        cur.execute(_DDL)
        for sql in _INDICES:
            cur.execute(sql)
        conn.commit()
        _schema_ok = True
    except Exception as e:
        print(f"[ShopifyPub] ensure_schema FAIL: {e}")
        try: conn.rollback()
        except Exception: pass
    finally:
        conn.close()


# ─── Estado del job (para la tarjeta web) ────────────────────────────
_job: dict | None = None


def get_status() -> dict:
    job = dict(_job) if _job else {"status": "idle"}
    if "errors" in job:
        job["errors"] = job["errors"][-15:]
    return job


def stop() -> bool:
    if _job and _job.get("status") == "running":
        _job["status"] = "stopped"
        return True
    return False


# ─── Importar los XLSX ya subidos ────────────────────────────────────
def _int_o_none(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def importar_carpeta(carpeta: str, lote: int = 500) -> dict:
    """
    Carga los XLSX Matrixify de `carpeta` en la tabla. Los procesa en orden
    de fecha de fichero: si un ISBN aparece en varias tandas, gana la mas
    reciente, que es la que esta viva en la tienda.

    Lee en streaming (read_only) porque son ~870 MB y no caben en memoria.
    """
    global _job
    ensure_schema()
    import openpyxl
    from psycopg2.extras import execute_values

    ficheros = sorted(glob.glob(os.path.join(carpeta, "*.xlsx")),
                      key=lambda f: os.path.getmtime(f))
    _job = {
        "status": "running", "accion": "importar",
        "carpeta": carpeta, "ficheros": len(ficheros),
        "started_at": datetime.now().isoformat(), "stage": "empezando",
        "fichero_actual": None, "filas": 0, "insertadas": 0,
        "errors": [], "elapsed_s": 0,
    }
    job = _job
    t0 = time.monotonic()
    destino = [dest for _, dest in COLUMNAS]
    sql = f"""
        INSERT INTO {TABLA} ({", ".join(destino)},
                             estado, fichero_origen, subido_en, cargado_en)
        VALUES %s
        ON CONFLICT (handle) DO UPDATE SET
            {", ".join(f"{d}=EXCLUDED.{d}" for d in destino if d != "handle")},
            estado='publicado',
            fichero_origen=EXCLUDED.fichero_origen,
            subido_en=EXCLUDED.subido_en,
            cargado_en=NOW()
    """
    plantilla = "(" + ",".join(["%s"] * (len(destino) + 3)) + ", NOW())"

    conn = db.get_connection()
    cur = conn.cursor()
    try:
        for f in ficheros:
            if job["status"] != "running":
                break
            nombre = os.path.basename(f)
            fecha = datetime.fromtimestamp(os.path.getmtime(f))
            job["fichero_actual"] = nombre
            job["stage"] = f"leyendo {nombre}"
            wb = openpyxl.load_workbook(f, read_only=True, data_only=True)
            ws = wb[wb.sheetnames[0]]
            it = ws.iter_rows(values_only=True)
            cabecera = list(next(it))
            idx = {h: i for i, h in enumerate(cabecera)}
            faltan = [c for c in CABECERAS if c not in idx]
            if faltan:
                job["errors"].append(f"{nombre}: faltan columnas {faltan[:3]}")
                wb.close()
                continue

            buffer = []
            i_handle = idx["Handle"]
            for r in it:
                # openpyxl en read_only devuelve la fila RECORTADA cuando las
                # ultimas celdas van vacias, asi que r puede ser mas corta que
                # la cabecera: hay que leer con red.
                if not r or len(r) <= i_handle or not r[i_handle]:
                    continue
                fila = []
                for cab, dest in COLUMNAS:
                    i = idx[cab]
                    v = r[i] if i < len(r) else None
                    if dest in ("variant_inventory_qty", "variant_grams"):
                        v = _int_o_none(v)
                    elif v is not None:
                        v = str(v).strip()
                    fila.append(v)
                buffer.append(tuple(fila) + ("publicado", nombre, fecha))
                job["filas"] += 1
                if len(buffer) >= lote:
                    execute_values(cur, sql, buffer, template=plantilla,
                                   page_size=lote)
                    conn.commit()
                    job["insertadas"] += len(buffer)
                    buffer = []
            if buffer:
                execute_values(cur, sql, buffer, template=plantilla,
                               page_size=len(buffer))
                conn.commit()
                job["insertadas"] += len(buffer)
            wb.close()
            print(f"[ShopifyPub] {nombre}: {job['insertadas']:,} acumuladas "
                  f"({time.monotonic() - t0:.0f}s)", flush=True)

        if job["status"] == "running":
            job["status"] = "completed"
        job["stage"] = "done"
    except Exception as e:
        job["status"] = "error"
        job["errors"].append(f"{type(e).__name__}: {e}"[:300])
        print(f"[ShopifyPub] importar FAIL: {e!r}")
        try: conn.rollback()
        except Exception: pass
    finally:
        conn.close()
        job["elapsed_s"] = round(time.monotonic() - t0, 1)
        _audit("importar",
               f"Importados {job['insertadas']:,} productos de Shopify desde "
               f"{job['ficheros']} ficheros ({job['elapsed_s']}s)", job,
               error=(job["status"] == "error"))
    return job


# ─── Consultas de estado ─────────────────────────────────────────────
def resumen() -> dict:
    """Cuantos hay publicados, generados y pendientes."""
    ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    out = {"publicados": 0, "generados": 0, "pendientes_bd": 0}
    try:
        db.execute_query(cur, f"SELECT estado, COUNT(*) FROM {TABLA} GROUP BY estado")
        por_estado = {r[0]: int(r[1]) for r in cur.fetchall()}
        out["publicados"] = por_estado.get("publicado", 0)
        out["generados"] = por_estado.get("generado", 0)
        out["por_estado"] = por_estado
    except Exception as e:
        out["error"] = str(e)[:150]
    finally:
        conn.close()
    return out


# Minimo para que una ficha no salga coja en la tienda. Medido sobre los
# 52.773 candidatos brutos del 31/07: 6.124 sin titulo (saldrian con el ISBN
# por nombre), 11.412 sin precio (no se pueden vender), 3.228 con una
# descripcion de una linea y 299 con un codigo interno que no es ISBN.
# Con estos filtros quedan 35.911 publicables de verdad.
DESC_MINIMA = int(os.environ.get("SHOPIFY_DESC_MINIMA", "120"))

# El precio va en cascada. `list_price` es el precio web ya calculado, pero
# esta vacio en 3.248 libros a los que el sync nunca se lo escribio; el PVP
# de verdad lo manda el proveedor en su CEGALD y Server A lo guarda en
# libros_proveedor.precio_con_iva. Sin esta cascada se quedaban fuera.
# El umbral de 2,90 es la regla API-15: por debajo no se publica.
_PRECIO_SQL = """
    COALESCE(NULLIF(m.list_price, 0), NULLIF(m.pvp_base, 0), prov.precio)
"""
_JOIN_PRECIO = """
    LEFT JOIN LATERAL (
        SELECT MAX(lp.precio_con_iva) AS precio
        FROM libros_proveedor lp
        WHERE lp.isbn = m.barcode AND lp.stock_disponible > 0
    ) prov ON true
"""

# Lo mismo que shopify_ficha.RELLENO, pero en SQL: la imagen generica de
# "sin portada" de Casa del Libro no cuenta como portada. Si contara, el
# libro pasaria el filtro y saldria a la tienda con el cartel de "sin
# imagen" puesto de cubierta, que es peor que no publicarlo todavia.
#
# Sin interrogantes a proposito. db.execute_query traduce '?' a '%s' en todo
# el texto de la consulta, literales de cadena incluidos, asi que un '?'
# dentro de esta expresion se convertia en un parametro que nadie rellena y
# psycopg2 cortaba con "IndexError: tuple index out of range". Por eso el
# final de la URL se escribe como "lo que no sea letra ni numero", que cubre
# el '?' de la query y el '#' del ancla sin escribir ninguno de los dos.
_RE_RELLENO = r"/defecto[0-9]*\.(jpg|jpeg|png|gif|webp)([^a-z0-9]|$)"


# El dia que productCreate empezo a publicar libros a medias. Separa lo que
# rompimos nosotros de lo que ya venia roto de la epoca del XLSX.
CORTE_AVERIA = "2026-11-27"


def _sin_relleno(col: str) -> str:
    return f"NULLIF(CASE WHEN {col} ~* '{_RE_RELLENO}' THEN '' ELSE {col} END, '')"


_SQL_CANDIDATOS = f"""
    FROM odoo_books_mirror m
    {_JOIN_PRECIO}
    WHERE m.barcode IS NOT NULL
      AND m.barcode ~ '^97[89]'
      AND NULLIF(m.name, '') IS NOT NULL
      AND m.name <> m.barcode
      AND COALESCE({_sin_relleno('m.cdl_image_url')},
                   {_sin_relleno('m.gbooks_thumbnail')}) IS NOT NULL
      AND NULLIF(m.description,'') IS NOT NULL
      AND LENGTH(m.description) >= {DESC_MINIMA}
      AND {_PRECIO_SQL} >= 2.90
      AND EXISTS (SELECT 1 FROM libros_proveedor lp
                  WHERE lp.isbn = m.barcode AND lp.stock_disponible > 0)
      AND NOT EXISTS (SELECT 1 FROM {TABLA} s WHERE s.handle = m.barcode)
"""


def candidatos_sin_publicar(limite: int | None = None) -> list[str]:
    """
    ISBN que deberian estar en la tienda y no estan.

    Exige: ISBN de verdad (978/979), titulo propio, portada, descripcion con
    cuerpo, precio y stock. El peso NO filtra: si falta se estima en 350 g
    (regla del cliente), que es lo que distingue a los de etiqueta 2.
    """
    ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        sql = f"SELECT m.barcode {_SQL_CANDIDATOS}"
        if limite:
            sql += f" LIMIT {int(limite)}"
        db.execute_query(cur, sql)
        return [r[0] for r in cur.fetchall()]
    finally:
        conn.close()


def candidatos_descartados() -> dict:
    """
    Por que se queda fuera cada candidato bruto. Para la tarjeta web: dice
    que hace falta conseguir para poder publicarlos.
    """
    ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    base = f"""
        FROM odoo_books_mirror m
        {_JOIN_PRECIO}
        WHERE m.barcode IS NOT NULL
          AND COALESCE(NULLIF(m.cdl_image_url,''),
                       NULLIF(m.gbooks_thumbnail,'')) IS NOT NULL
          AND NULLIF(m.description,'') IS NOT NULL
          AND EXISTS (SELECT 1 FROM libros_proveedor lp
                      WHERE lp.isbn = m.barcode AND lp.stock_disponible > 0)
          AND NOT EXISTS (SELECT 1 FROM {TABLA} s WHERE s.handle = m.barcode)
    """
    try:
        db.execute_query(cur, f"""
            SELECT COUNT(*),
                   COUNT(*) FILTER (WHERE NULLIF(m.name,'') IS NULL
                                       OR m.name = m.barcode),
                   COUNT(*) FILTER (WHERE COALESCE({_PRECIO_SQL}, 0) < 2.90),
                   COUNT(*) FILTER (WHERE LENGTH(m.description) < {DESC_MINIMA}),
                   COUNT(*) FILTER (WHERE m.barcode !~ '^97[89]'),
                   COUNT(*) FILTER (WHERE NULLIF(m.cdl_author,'') IS NULL)
            {base}
        """)
        r = cur.fetchone()
        return {"brutos": int(r[0]), "sin_titulo": int(r[1]),
                "sin_precio": int(r[2]), "descripcion_corta": int(r[3]),
                "sin_isbn": int(r[4]), "sin_autor": int(r[5])}
    except Exception as e:
        return {"error": str(e)[:150]}
    finally:
        conn.close()


def taxonomia() -> dict:
    """Las madres y categorias reales que usa la tienda, sacadas de lo subido."""
    ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    madres, cats = {}, {}
    try:
        db.execute_query(cur, f"""
            SELECT trim(t) AS etiqueta, COUNT(*)
            FROM {TABLA}, unnest(string_to_array(tags, ',')) AS t
            WHERE tags IS NOT NULL
            GROUP BY 1 ORDER BY 2 DESC
        """)
        for etiqueta, n in cur.fetchall():
            if etiqueta.startswith("madre:"):
                madres[etiqueta] = int(n)
            elif etiqueta.startswith("cat:"):
                cats[etiqueta] = int(n)
    except Exception as e:
        print(f"[ShopifyPub] taxonomia FAIL: {e}")
    finally:
        conn.close()
    return {"madres": madres, "cats": cats}


# ─── Auditoria contra la tienda ──────────────────────────────────────
def auditar(escribir: bool = True) -> dict:
    """
    Compara la tienda con nuestra tabla y la pone al dia.

    Los ficheros Matrixify no son toda la verdad: el 31/07 habia 11.971
    productos en Shopify que no venian de ahi (los mete la app de Odoo). Sin
    cruzar contra la tienda, 11.697 de nuestros "candidatos" ya estaban
    publicados y habriamos gastado ~34M de tokens en regenerarlos.

    Con escribir=True los que falten se anotan como publicados, para que la
    consulta de candidatos deje de proponerlos.
    """
    global _job
    import shopify_api as sa
    from psycopg2.extras import execute_values

    ensure_schema()
    _job = {
        "status": "running", "accion": "auditar",
        "started_at": datetime.now().isoformat(), "stage": "exportando de Shopify",
        "en_shopify": 0, "en_tabla": 0, "solo_en_shopify": 0,
        "solo_en_tabla": 0, "anotados": 0, "corregidos": 0, "candidatos": 0,
        "errors": [], "elapsed_s": 0,
    }
    job = _job
    t0 = time.monotonic()
    try:
        productos = sa.exportar_handles()
        handles = {p["handle"] for p in productos if p.get("handle")}
        job["en_shopify"] = len(handles)

        conn = db.get_connection()
        cur = conn.cursor()
        try:
            db.execute_query(cur, f"SELECT handle FROM {TABLA}")
            tabla = {r[0] for r in cur.fetchall()}
            job["en_tabla"] = len(tabla)
            faltan = sorted(handles - tabla)
            job["solo_en_shopify"] = len(faltan)
            job["solo_en_tabla"] = len(tabla - handles)

            if escribir and faltan:
                job["stage"] = "anotando los que faltaban"
                execute_values(cur, f"""
                    INSERT INTO {TABLA} (handle, estado, fichero_origen, cargado_en)
                    VALUES %s
                    ON CONFLICT (handle) DO UPDATE
                    SET estado='publicado', cargado_en=NOW()
                """, [(h,) for h in faltan],
                    template="(%s, 'publicado', 'shopify-api', NOW())",
                    page_size=1000)
                conn.commit()
                job["anotados"] = len(faltan)

            # Los que YA estaban en la tabla pero mal marcados. Antes solo se
            # anotaban los desconocidos (handles - tabla), asi que una ficha
            # generada y publicada despues se quedaba en 'generado' para
            # siempre: cada intento de publicar la reintentaba y Shopify
            # respondia "Handle already in use". Seis fichas del 31/07 se
            # quedaron asi y reaparecian en cada corrida.
            if escribir:
                job["stage"] = "corrigiendo los mal marcados"
                ya = sorted(handles & tabla)
                if ya:
                    for i in range(0, len(ya), 5000):
                        db.execute_query(cur, f"""
                            UPDATE {TABLA} SET estado='publicado', cargado_en=NOW()
                            WHERE estado <> 'publicado' AND handle = ANY(%s)
                        """, (ya[i:i + 5000],))
                        job["corregidos"] += cur.rowcount or 0
                    conn.commit()
        finally:
            conn.close()

        job["candidatos"] = len(candidatos_sin_publicar())
        job["status"] = "completed"
        job["stage"] = "done"
    except Exception as e:
        job["status"] = "error"
        job["errors"].append(f"{type(e).__name__}: {e}"[:300])
        print(f"[ShopifyPub] auditar FAIL: {e!r}")
    finally:
        job["elapsed_s"] = round(time.monotonic() - t0, 1)
        _audit("auditar",
               f"Auditoria Shopify: {job['en_shopify']:,} en la tienda, "
               f"{job['en_tabla']:,} en la tabla, {job['solo_en_shopify']:,} solo "
               f"en la tienda ({job['anotados']:,} anotados, "
               f"{job['corregidos']:,} mal marcados corregidos), quedan "
               f"{job['candidatos']:,} por publicar ({job['elapsed_s']}s)", job,
               error=(job["status"] == "error"))
    return job


# ─── Generar fichas ──────────────────────────────────────────────────
CONCURRENCIA = int(os.environ.get("SHOPIFY_GEN_CONCURRENCIA", "10"))
DIR_SALIDA = os.environ.get("SHOPIFY_DIR", "reports")


def descartar_generadas(dry_run: bool = True) -> dict:
    """
    Borra las fichas que estan en 'generado' para que se vuelvan a generar.

    Hace falta porque candidatos_sin_publicar() excluye todo lo que ya tiene
    fila en la tabla: sin esto, una ficha mal generada se queda como esta
    para siempre. Las publicadas NO se tocan -son lo que hay en la tienda-,
    solo lo que aun no ha salido de casa.
    """
    ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        db.execute_query(cur, f"SELECT COUNT(*) FROM {TABLA} WHERE estado = 'generado'")
        cuantas = int(cur.fetchone()[0])
        if dry_run:
            return {"status": "completed", "dry_run": True, "borraria": cuantas}
        db.execute_query(cur, f"DELETE FROM {TABLA} WHERE estado = 'generado'")
        borradas = cur.rowcount or 0
        conn.commit()
        return {"status": "completed", "dry_run": False, "borradas": borradas}
    finally:
        conn.close()


def _guardar_fichas(filas: list[dict]):
    """Deja las fichas en la tabla como 'generado', listas para exportar."""
    from psycopg2.extras import execute_values
    destino = [dest for _, dest in COLUMNAS]
    sql = f"""
        INSERT INTO {TABLA} ({", ".join(destino)}, estado, generado_en, cargado_en)
        VALUES %s
        ON CONFLICT (handle) DO UPDATE SET
            {", ".join(f"{d}=EXCLUDED.{d}" for d in destino if d != "handle")},
            estado='generado', generado_en=NOW(), cargado_en=NOW()
    """
    plantilla = "(" + ",".join(["%s"] * len(destino)) + ", 'generado', NOW(), NOW())"
    valores = []
    for f in filas:
        fila = []
        for cab, dest in COLUMNAS:
            v = f.get(cab)
            if dest in ("variant_inventory_qty", "variant_grams"):
                v = _int_o_none(v)
            fila.append(v)
        valores.append(tuple(fila))
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        execute_values(cur, sql, valores, template=plantilla,
                       page_size=len(valores))
        conn.commit()
    finally:
        conn.close()


def generar_fichas(limite: int | None = None,
                   concurrencia: int | None = None,
                   lote_guardado: int = 50) -> dict:
    """
    Genera con IA las fichas de los candidatos y las guarda como 'generado'.

    NO publica nada: solo escribe en nuestra tabla. La subida a la tienda es
    otro paso (XLSX o API). Se guarda por lotes segun van saliendo, asi que
    una interrupcion no tira por la borda lo ya generado.
    """
    global _job
    import concurrent.futures as cf
    import shopify_ficha as sf

    ensure_schema()
    isbns = candidatos_sin_publicar(limite=limite)
    conc = concurrencia or CONCURRENCIA
    _job = {
        "status": "running", "accion": "generar",
        "started_at": datetime.now().isoformat(), "stage": "generando",
        "total": len(isbns), "generadas": 0, "fallidas": 0,
        "tokens_entrada": 0, "tokens_salida": 0, "llamadas": 0,
        "concurrencia": conc, "errors": [], "elapsed_s": 0,
    }
    job = _job
    t0 = time.monotonic()
    try:
        sf.taxonomia()          # cachear antes de repartir hilos
        pendientes = []
        with cf.ThreadPoolExecutor(max_workers=conc) as ex:
            futuros = {ex.submit(sf.generar, i): i for i in isbns}
            for fut in cf.as_completed(futuros):
                if job["status"] != "running":
                    break
                isbn = futuros[fut]
                try:
                    fila, uso = fut.result()
                    pendientes.append(fila)
                    job["generadas"] += 1
                    job["tokens_entrada"] += uso["prompt_tokens"]
                    job["tokens_salida"] += uso["completion_tokens"]
                    job["llamadas"] += uso["llamadas"]
                except Exception as e:
                    job["fallidas"] += 1
                    if len(job["errors"]) < 40:
                        job["errors"].append(f"{isbn}: {type(e).__name__}: {str(e)[:110]}")
                if len(pendientes) >= lote_guardado:
                    _guardar_fichas(pendientes)
                    pendientes = []
                    print(f"[ShopifyPub] {job['generadas']:,}/{job['total']:,} "
                          f"({time.monotonic() - t0:.0f}s)", flush=True)
        if pendientes:
            _guardar_fichas(pendientes)
        if job["status"] == "running":
            job["status"] = "completed"
        job["stage"] = "done"
    except Exception as e:
        job["status"] = "error"
        job["errors"].append(f"{type(e).__name__}: {e}"[:300])
        print(f"[ShopifyPub] generar FAIL: {e!r}")
    finally:
        job["elapsed_s"] = round(time.monotonic() - t0, 1)
        _audit("generar_fichas",
               f"Generadas {job['generadas']:,} fichas para Shopify "
               f"({job['fallidas']} fallidas, "
               f"{job['tokens_entrada'] + job['tokens_salida']:,} tokens, "
               f"{job['elapsed_s']}s)", job,
               error=(job["status"] == "error"))
    return job


# ─── Publicar en la tienda ───────────────────────────────────────────
def publicar(limite: int | None = None, dry_run: bool = True,
             canal_online: bool = True) -> dict:
    """
    Sube a Shopify las fichas que estan como 'generado'.

    Shopify corta en 1.000 variantes nuevas al dia por encima de 50.000, asi
    que hay tope. Lo que no entra hoy se queda como 'generado' y sale manana.
    Empezar SIEMPRE con dry_run=True: dice que subiria sin tocar la tienda.
    """
    global _job
    import shopify_api as sa

    ensure_schema()
    tope = min(limite or sa.TOPE_DIARIO, sa.TOPE_DIARIO)
    _job = {
        "status": "running", "accion": "publicar", "dry_run": dry_run,
        "started_at": datetime.now().isoformat(), "stage": "leyendo fichas",
        "disponibles": 0, "tope": tope, "publicados": 0, "fallidos": 0,
        "ya_estaban": 0, "errors": [], "elapsed_s": 0,
    }
    job = _job
    t0 = time.monotonic()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        db.execute_query(cur, f"SELECT COUNT(*) FROM {TABLA} WHERE estado='generado'")
        job["disponibles"] = int(cur.fetchone()[0])
        db.execute_query(cur, f"""
            SELECT {", ".join(d for _, d in COLUMNAS)}
            FROM {TABLA} WHERE estado='generado' ORDER BY handle LIMIT {tope}
        """)
        filas = [dict(zip(CABECERAS, r)) for r in cur.fetchall()]
        job["a_publicar"] = len(filas)

        if dry_run:
            job["muestra"] = [{"handle": f["Handle"], "title": f["Title"],
                               "tags": f["Tags"]} for f in filas[:20]]
            job["stage"] = "dry_run_done"
            job["status"] = "completed"
            return job

        canales_ids = []
        if canal_online:
            for c in sa.canales():
                if c["nombre"] in ("Online Store", "Shop"):
                    canales_ids.append(f"gid://shopify/Publication/{c['id']}")

        job["stage"] = "publicando"
        for fila in filas:
            if job["status"] != "running":
                break
            try:
                res = sa.crear_producto(fila, canales_ids or None)
                db.execute_query(cur, f"""
                    UPDATE {TABLA} SET estado='publicado', cargado_en=NOW()
                    WHERE handle = ?
                """, (fila["Handle"],))
                conn.commit()
                job["publicados"] += 1
                if job["publicados"] % 50 == 0:
                    print(f"[ShopifyPub] {job['publicados']}/{len(filas)} "
                          f"({time.monotonic() - t0:.0f}s)", flush=True)
            except Exception as e:
                # "Handle already in use" no es un fallo: es Shopify diciendo
                # que ese libro YA esta publicado y nuestra tabla no se habia
                # enterado. Se marca y se sigue, que si no vuelve a intentarse
                # en cada corrida y siempre falla igual.
                if "handle" in str(e).lower() and "already in use" in str(e).lower():
                    db.execute_query(cur, f"""
                        UPDATE {TABLA} SET estado='publicado', cargado_en=NOW()
                        WHERE handle = ?
                    """, (fila["Handle"],))
                    conn.commit()
                    job["ya_estaban"] = job.get("ya_estaban", 0) + 1
                    continue
                job["fallidos"] += 1
                if len(job["errors"]) < 40:
                    job["errors"].append(f"{fila['Handle']}: {str(e)[:130]}")
        if job["status"] == "running":
            job["status"] = "completed"
        job["stage"] = "done"
    except Exception as e:
        job["status"] = "error"
        job["errors"].append(f"{type(e).__name__}: {e}"[:300])
        print(f"[ShopifyPub] publicar FAIL: {e!r}")
    finally:
        conn.close()
        job["elapsed_s"] = round(time.monotonic() - t0, 1)
        if not dry_run:
            _audit("publicar",
                   f"Publicados en Shopify {job['publicados']:,} productos "
                   f"({job['fallidos']} fallidos, {job['elapsed_s']}s)", job,
                   error=(job["status"] == "error" or job["fallidos"] > 0))
    return job


def reparar_publicados(dry_run: bool = True, limite: int | None = None,
                       desde: str = "2026-11-27",
                       canal_online: bool = True) -> dict:
    """
    Completa los libros que se publicaron a medias.

    Entre el 27/11 y el 04/12 el cron subio 7.196 libros con productCreate,
    que de las 23 columnas solo mandaba 8: salieron a 0,00 EUR, sin portada,
    sin SKU y sin autor ni año. La ficha entera sigue aqui, asi que no hay
    que borrarlos ni regenerarlos: basta reenviarla con productSet, que es un
    upsert por handle.

    `desde` acota por cargado_en al tramo que sabemos roto. Ampliarlo a lo
    subido con Matrixify no haria falta -aquello si llevaba las 23 columnas- y
    ademas les duplicaria la portada.

    Empezar SIEMPRE con dry_run=True.
    """
    global _job
    import shopify_api as sa

    ensure_schema()
    _job = {
        "status": "running", "accion": "reparar", "dry_run": dry_run,
        "started_at": datetime.now().isoformat(), "stage": "leyendo fichas",
        "pendientes": 0, "reparados": 0, "fallidos": 0, "errors": [],
        "elapsed_s": 0,
    }
    job = _job
    t0 = time.monotonic()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        filtro = (f"WHERE estado = 'publicado' AND reparado_en IS NULL "
                  f"AND cargado_en >= '{desde}'")
        db.execute_query(cur, f"SELECT COUNT(*) FROM {TABLA} {filtro}")
        job["pendientes"] = int(cur.fetchone()[0])

        tope = limite or job["pendientes"]
        db.execute_query(cur, f"""
            SELECT {", ".join(d for _, d in COLUMNAS)}
            FROM {TABLA} {filtro} ORDER BY cargado_en LIMIT {tope}
        """)
        filas = [dict(zip(CABECERAS, r)) for r in cur.fetchall()]
        job["a_reparar"] = len(filas)

        if dry_run:
            job["muestra"] = [{"handle": f["Handle"], "title": f["Title"],
                               "precio": f["Variant Price"],
                               "imagen": bool(f["Image Src"])} for f in filas[:20]]
            job["stage"] = "dry_run_done"
            job["status"] = "completed"
            return job

        canales_ids = []
        if canal_online:
            for c in sa.canales():
                if c["nombre"] in ("Online Store", "Shop"):
                    canales_ids.append(f"gid://shopify/Publication/{c['id']}")

        job["stage"] = "reparando"
        for fila in filas:
            if job["status"] != "running":
                break
            try:
                sa.guardar_producto(fila, canales_ids or None)
                db.execute_query(cur, f"""
                    UPDATE {TABLA} SET reparado_en = NOW() WHERE handle = ?
                """, (fila["Handle"],))
                conn.commit()
                job["reparados"] += 1
                if job["reparados"] % 50 == 0:
                    print(f"[ShopifyPub] reparados {job['reparados']}/{len(filas)} "
                          f"({time.monotonic() - t0:.0f}s)", flush=True)
            except Exception as e:
                job["fallidos"] += 1
                # 400 y no 130: el primer intento fallo por un campo mal y el
                # mensaje de Shopify venia cortado justo donde decia cual.
                if len(job["errors"]) < 40:
                    job["errors"].append(f"{fila['Handle']}: {str(e)[:400]}")
        if job["status"] == "running":
            job["status"] = "completed"
        job["stage"] = "done"
    except Exception as e:
        job["status"] = "error"
        job["errors"].append(f"{type(e).__name__}: {e}"[:300])
        print(f"[ShopifyPub] reparar FAIL: {e!r}")
    finally:
        conn.close()
        job["elapsed_s"] = round(time.monotonic() - t0, 1)
        if not dry_run:
            _audit("reparar",
                   f"Reparados en Shopify {job['reparados']:,} productos "
                   f"({job['fallidos']} fallidos, {job['elapsed_s']}s)", job,
                   error=(job["status"] == "error" or job["fallidos"] > 0))
    return job


def portadas_resumen() -> dict:
    """
    Cuantos libros publicados se pueden vender y a cuantos les falta la
    portada.

    "Disponible" es lo mismo que en el resto del sistema: que algun proveedor
    nos diga que tiene existencias. No es lo que Shopify ensena como
    comprable -eso depende de que el inventario haya llegado a la tienda-, y
    las dos cifras pueden no coincidir.

    Shopify no sirve para esto: productsCount se planta en 10.000 y responde
    "al menos", asi que a partir de ahi solo lo sabe la base de datos.
    """
    ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        db.execute_query(cur, f"""
            SELECT
              COUNT(*)                                        AS publicados,
              COUNT(*) FILTER (WHERE con_stock)               AS disponibles,
              COUNT(*) FILTER (WHERE sin_portada)             AS sin_portada,
              COUNT(*) FILTER (WHERE con_stock AND sin_portada)
                                                              AS disponibles_sin_portada,
              COUNT(*) FILTER (WHERE con_stock AND sin_precio)
                                                              AS disponibles_sin_precio
            FROM (
              SELECT
                NULLIF(s.image_src, '') IS NULL AS sin_portada,
                COALESCE(NULLIF(s.variant_price, '')::numeric, 0) < 2.90 AS sin_precio,
                EXISTS (
                  SELECT 1 FROM libros_proveedor lp
                  WHERE lp.isbn = s.handle AND lp.stock_disponible > 0
                ) AS con_stock
              FROM {TABLA} s
              WHERE s.estado = 'publicado'
            ) t
        """)
        f = cur.fetchone()
        pub, disp, sin_p, disp_sin_p, disp_sin_precio = (int(x) for x in f)
        return {
            "status": "ok",
            "generado_en": datetime.now().isoformat(),
            "publicados": pub,
            "disponibles": disp,
            "agotados": pub - disp,
            "sin_portada": sin_p,
            "disponibles_sin_portada": disp_sin_p,
            "disponibles_con_portada": disp - disp_sin_p,
            "disponibles_sin_precio": disp_sin_precio,
            "pct_disponibles_sin_portada": round(100.0 * disp_sin_p / disp, 2) if disp else 0.0,
        }
    finally:
        conn.close()


# Los dos rastros que deja un texto mal decodificado. La 'a' con
# circunflejo y la 'A' con tilde casi nunca aparecen de verdad en un titulo
# en español o ingles, y cuando aparecen van solas; aqui van siempre
# pegadas a otro caracter raro.
# Escritos como codigo y no como caracter a proposito: este fichero
# viaja a un contenedor y un literal raro se rompe en silencio.
_MARCAS_MOJIBAKE = (chr(0xE2), chr(0xC3))


def mojibake_resumen(limite: int = 20) -> dict:
    """
    Cuantos titulos llevan texto mal decodificado y que secuencias son.

    El histograma es lo util: con el se escribe la tabla de equivalencias
    a partir de los datos y no a ojo. Se midio que NO es una doble
    codificacion reversible -los bytes 0x80 y 0x99 del apostrofe aparecen
    cambiados por 0xC7 y 0xD6, no conservados-, asi que no hay conversion
    automatica que lo deshaga.
    """
    ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    # STRPOS y no LIKE: db.execute_query llama a psycopg2 con una tupla de
    # parametros, asi que un '%' suelto en el texto de la consulta lo toma
    # por un marcador de formato y revienta. Es la misma trampa que el '?'.
    marcas = " OR ".join(
        f"STRPOS(m.name, '{c}') > 0" for c in _MARCAS_MOJIBAKE)
    marcas_s = " OR ".join(
        f"STRPOS(s.title, '{c}') > 0" for c in _MARCAS_MOJIBAKE)
    out = {"status": "ok", "generado_en": datetime.now().isoformat()}
    try:
        db.execute_query(cur, f"""
            SELECT COUNT(*) FROM odoo_books_mirror m WHERE {marcas}
        """)
        out["mirror_afectados"] = int(cur.fetchone()[0])

        db.execute_query(cur, f"""
            SELECT COUNT(*),
                   COUNT(*) FILTER (WHERE EXISTS (
                     SELECT 1 FROM libros_proveedor lp
                     WHERE lp.isbn = s.handle AND lp.stock_disponible > 0))
            FROM {TABLA} s
            WHERE s.estado = 'publicado' AND ({marcas_s})
        """)
        pub, vend = (int(x) for x in cur.fetchone())
        out["publicados_afectados"] = pub
        out["de_esos_vendibles"] = vend

        # Que secuencias concretas aparecen, para construir la tabla.
        marca = _MARCAS_MOJIBAKE[0]
        db.execute_query(cur, f"""
            SELECT trozo, COUNT(*) AS veces FROM (
              SELECT SUBSTRING(m.name FROM STRPOS(m.name, '{marca}') FOR 3) AS trozo
              FROM odoo_books_mirror m
              WHERE STRPOS(m.name, '{marca}') > 0
            ) t
            WHERE trozo <> ''
            GROUP BY trozo ORDER BY veces DESC LIMIT {int(limite)}
        """)
        out["secuencias"] = [
            {"trozo": tr, "codigos": [hex(ord(c)) for c in tr], "veces": int(v)}
            for tr, v in cur.fetchall()]

        db.execute_query(cur, f"""
            SELECT m.barcode, m.name FROM odoo_books_mirror m
            WHERE {marcas} ORDER BY m.barcode LIMIT 10
        """)
        out["muestra"] = [{"isbn": b, "titulo": n} for b, n in cur.fetchall()]
        return out
    finally:
        conn.close()


def precios_faltantes(limite: int = 20) -> dict:
    """
    De los libros que se pueden vender, cuales estan a 0,00 y de donde
    podria salir su precio.

    Hay cuatro sitios donde puede haber precio y conviene no confundirlos:

      tienda    - lo que Shopify cobra HOY, leido por shopify_precios. Si
                  aqui hay precio y en nuestra tabla no, el que esta viejo
                  es nuestro registro y no hay dinero perdido.
      referencia- pvp_referencia, el PVP de catalogo con sus capas.
      catalogo  - catalogo_publicable.precio_odoo, ya calculado.
      proveedor - lo que manda el proveedor que tiene existencias.

    Lo unico irrecuperable es la ultima columna: ni uno solo de los cuatro.
    """
    ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    base = f"""
        FROM {TABLA} s
        LEFT JOIN shopify_precio p     ON p.handle = s.handle
        LEFT JOIN pvp_referencia r     ON r.isbn = s.handle
        LEFT JOIN catalogo_publicable c ON c.isbn = s.handle
        LEFT JOIN LATERAL (
            SELECT MAX(lp.precio_con_iva) AS precio
            FROM libros_proveedor lp
            WHERE lp.isbn = s.handle AND lp.stock_disponible > 0
        ) prov ON true
        WHERE s.estado = 'publicado'
          AND COALESCE(NULLIF(s.variant_price, '')::numeric, 0) < 2.90
          AND EXISTS (SELECT 1 FROM libros_proveedor lp2
                      WHERE lp2.isbn = s.handle AND lp2.stock_disponible > 0)
    """
    try:
        db.execute_query(cur, f"""
            SELECT
              COUNT(*),
              COUNT(*) FILTER (WHERE COALESCE(p.precio_tienda, 0) >= 2.90),
              COUNT(*) FILTER (WHERE COALESCE(r.pvp, 0) >= 2.90),
              COUNT(*) FILTER (WHERE COALESCE(c.precio_odoo, 0) >= 2.90),
              COUNT(*) FILTER (WHERE COALESCE(prov.precio, 0) >= 2.90),
              COUNT(*) FILTER (WHERE COALESCE(p.precio_tienda, 0) < 2.90
                                 AND COALESCE(r.pvp, 0) < 2.90
                                 AND COALESCE(c.precio_odoo, 0) < 2.90
                                 AND COALESCE(prov.precio, 0) < 2.90)
            {base}
        """)
        total, en_tienda, con_ref, con_cat, con_prov, sin_nada = (
            int(x) for x in cur.fetchone())

        db.execute_query(cur, f"""
            SELECT s.handle, s.title, s.variant_price,
                   p.precio_tienda, r.pvp, c.precio_odoo, prov.precio
            {base}
            ORDER BY s.handle
            LIMIT {int(limite)}
        """)
        muestra = [{
            "isbn": h,
            "titulo": (t or "")[:60],
            "precio_que_anotamos": vp,
            "precio_en_la_tienda": float(pt) if pt is not None else None,
            "referencia": float(pvp) if pvp is not None else None,
            "catalogo": float(po) if po is not None else None,
            "proveedor": float(pp) if pp is not None else None,
        } for h, t, vp, pt, pvp, po, pp in cur.fetchall()]

        return {
            "status": "ok",
            "generado_en": datetime.now().isoformat(),
            "a_cero_en_nuestra_tabla": total,
            "pero_la_tienda_si_cobra": en_tienda,
            "tienen_referencia": con_ref,
            "tienen_precio_de_catalogo": con_cat,
            "tienen_precio_de_proveedor": con_prov,
            "sin_precio_en_ningun_sitio": sin_nada,
            "muestra": muestra,
        }
    finally:
        conn.close()


def portadas_de_relleno(dry_run: bool = True, a_borrador: bool = True,
                        limite: int | None = None) -> dict:
    """
    Quita de la tienda las portadas que no son portadas.

    Casa del Libro devuelve una imagen generica -defecto1.jpg, defecto2.jpg...-
    cuando no tiene la cubierta, y la subiamos como si lo fuera. En la tienda
    queda peor que no tener imagen: parece descuido en vez de un dato que
    falta. De ahora en adelante ni se publican ni se suben, pero los que ya
    salieron hay que limpiarlos.

    `a_borrador` los saca del escaparate mientras no tengan cubierta de
    verdad, que es la regla que ya teniamos: sin portada no se publica. En
    cuanto el proveedor mande la buena, vuelven solos por el camino normal.

    Tambien vacia `image_src` en nuestra tabla, para que una reparacion
    posterior no la vuelva a subir.
    """
    global _job
    import shopify_api as sa

    ensure_schema()
    _job = {
        "status": "running", "accion": "portadas", "dry_run": dry_run,
        "started_at": datetime.now().isoformat(), "stage": "buscando",
        "encontradas": 0, "limpiadas": 0, "fallidos": 0, "errors": [],
        "elapsed_s": 0,
    }
    job = _job
    t0 = time.monotonic()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        filtro = (f"WHERE estado = 'publicado' "
                  f"AND image_src ~* '{_RE_RELLENO}'")
        db.execute_query(cur, f"SELECT COUNT(*) FROM {TABLA} {filtro}")
        job["encontradas"] = int(cur.fetchone()[0])

        # Cuantas son de la averia de productCreate y cuantas venian de antes,
        # de la epoca del XLSX. Importa para saber que arreglamos nosotros y
        # que llevaba meses puesto.
        db.execute_query(cur, f"""
            SELECT COUNT(*) FROM {TABLA} {filtro}
              AND cargado_en >= '{CORTE_AVERIA}'
        """)
        job["de_la_averia"] = int(cur.fetchone()[0])
        job["anteriores"] = job["encontradas"] - job["de_la_averia"]

        tope = limite or job["encontradas"]
        db.execute_query(cur, f"""
            SELECT {", ".join(d for _, d in COLUMNAS)}
            FROM {TABLA} {filtro} ORDER BY handle LIMIT {tope}
        """)
        filas = [dict(zip(CABECERAS, r)) for r in cur.fetchall()]

        if dry_run:
            job["muestra"] = [{"handle": f["Handle"], "title": f["Title"],
                               "imagen": f["Image Src"]} for f in filas[:20]]
            job["stage"] = "dry_run_done"
            job["status"] = "completed"
            return job

        job["stage"] = "limpiando"
        for fila in filas:
            if job["status"] != "running":
                break
            try:
                if a_borrador:
                    fila["Status"] = "draft"
                sa.guardar_producto(fila, None, borrar_imagenes=True)
                db.execute_query(cur, f"""
                    UPDATE {TABLA} SET image_src = '', image_alt_text = ''
                    WHERE handle = ?
                """, (fila["Handle"],))
                conn.commit()
                job["limpiadas"] += 1
            except Exception as e:
                job["fallidos"] += 1
                if len(job["errors"]) < 40:
                    job["errors"].append(f"{fila['Handle']}: {str(e)[:400]}")
        if job["status"] == "running":
            job["status"] = "completed"
        job["stage"] = "done"
    except Exception as e:
        job["status"] = "error"
        job["errors"].append(f"{type(e).__name__}: {e}"[:300])
        print(f"[ShopifyPub] portadas FAIL: {e!r}")
    finally:
        conn.close()
        job["elapsed_s"] = round(time.monotonic() - t0, 1)
        if not dry_run:
            _audit("portadas-de-relleno",
                   f"Quitadas {job['limpiadas']:,} portadas de relleno "
                   f"({job['fallidos']} fallidos, {job['elapsed_s']}s)", job,
                   error=(job["status"] == "error" or job["fallidos"] > 0))
    return job


# ─── Exportar el XLSX Matrixify ──────────────────────────────────────
def exportar_xlsx(destino: str | None = None, estado: str = "generado",
                  limite: int | None = None) -> dict:
    """
    Escribe el XLSX que se sube con Matrixify, leyendo de la tabla.

    En modo write_only para no cargar el libro entero en memoria: son cientos
    de miles de filas con 4 KB de HTML cada una.
    """
    global _job
    import openpyxl

    ensure_schema()
    os.makedirs(DIR_SALIDA, exist_ok=True)
    if not destino:
        marca = datetime.now().strftime("%Y%m%d_%H%M")
        destino = os.path.join(DIR_SALIDA, f"Kalamo_Matrixify_{marca}.xlsx")
    _job = {
        "status": "running", "accion": "exportar",
        "started_at": datetime.now().isoformat(), "stage": "exportando",
        "destino": destino, "estado": estado, "filas": 0,
        "errors": [], "elapsed_s": 0,
    }
    job = _job
    t0 = time.monotonic()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        wb = openpyxl.Workbook(write_only=True)
        ws = wb.create_sheet("Products")
        ws.append(CABECERAS)
        sql = f"""SELECT {", ".join(d for _, d in COLUMNAS)}
                  FROM {TABLA} WHERE estado = ? ORDER BY handle"""
        if limite:
            sql += f" LIMIT {int(limite)}"
        db.execute_query(cur, sql, (estado,))
        while True:
            filas = cur.fetchmany(1000)
            if not filas:
                break
            for r in filas:
                ws.append(["" if v is None else v for v in r])
                job["filas"] += 1
        wb.save(destino)
        wb.close()
        job["tamano_mb"] = round(os.path.getsize(destino) / 1024 / 1024, 1)
        job["status"] = "completed"
        job["stage"] = "done"
    except Exception as e:
        job["status"] = "error"
        job["errors"].append(f"{type(e).__name__}: {e}"[:300])
        print(f"[ShopifyPub] exportar FAIL: {e!r}")
    finally:
        conn.close()
        job["elapsed_s"] = round(time.monotonic() - t0, 1)
        _audit("exportar_xlsx",
               f"Exportadas {job['filas']:,} fichas a {os.path.basename(destino)} "
               f"({job.get('tamano_mb', 0)} MB, {job['elapsed_s']}s)", job,
               error=(job["status"] == "error"))
    return job


def _audit(evento: str, resumen_txt: str, detalle: dict, error: bool = False):
    try:
        import audit_log
        audit_log.log_event("shopify", evento, resumen_txt,
                            detalle={k: v for k, v in detalle.items()
                                     if k != "errors"},
                            nivel="error" if error else "info")
    except Exception:
        pass


if __name__ == "__main__":
    import sys
    accion = sys.argv[1] if len(sys.argv) > 1 else "resumen"
    if accion == "importar":
        carpeta = sys.argv[2] if len(sys.argv) > 2 else "todos los libros webs"
        print(importar_carpeta(carpeta))
    elif accion == "resumen":
        print(resumen())
    elif accion == "taxonomia":
        t = taxonomia()
        print(f"{len(t['madres'])} madres, {len(t['cats'])} categorias")


# ── Cron de publicacion ─────────────────────────────────────────────────
# Generar y publicar era lo unico que seguia dependiendo de que alguien se
# acordara, y se notaba: del 7 al 21 de agosto no se publico nada, y el 21
# salieron 897 libros solo porque habia dos personas mirando. Quedan 24.613
# candidatos, que a 900 al dia son casi un mes de tarea sin dueno.
#
# El tope de 900 no es nuestro: Shopify solo admite 1.000 productos nuevos
# al dia por encima de 50.000 variantes, y se deja margen.
#
# Una vez al dia basta, porque el tope es diario. Se hace de madrugada: la
# generacion con IA tarda un cuarto de hora larga y la subida otro tanto.

CRON_INTERVAL_S = int(os.environ.get("SHOPIFY_PUB_CRON_INTERVAL_S", str(24 * 3600)))
HORA_PUBLICAR = int(os.environ.get("SHOPIFY_PUB_HORA", "3"))

_cron_task = None
_cron_state: dict = {
    "enabled": False, "interval_s": CRON_INTERVAL_S,
    "hora": HORA_PUBLICAR, "last_run_at": None, "last_summary": None,
    "next_run_at": None, "runs_total": 0, "generadas_total": 0,
    "publicadas_total": 0, "errors": [],
}


def get_cron_status() -> dict:
    out = dict(_cron_state)
    out["errors"] = out.get("errors", [])[-10:]
    out["task_running"] = bool(_cron_task and not _cron_task.done())
    return out


async def _ciclo_publicacion() -> dict:
    """
    Una vuelta completa: generar fichas hasta el tope y subir lo que haya.

    Se genera ANTES de publicar y en la misma vuelta, porque una ficha
    generada y no subida no sirve de nada: quedaron 25 asi desde el 7 de
    agosto hasta que alguien lo miro dos semanas despues.
    """
    import asyncio as _a
    # shopify_api se importa dentro de cada funcion en este modulo (arranque
    # perezoso: sin credenciales de Shopify el import falla y tumbaria el
    # panel entero). Aqui faltaba, y el cron llevaba desde el 21/08 muriendo
    # con NameError en cada ciclo sin publicar una sola ficha.
    import shopify_api as sa

    # gen_pedidas/gen_fallidas van aparte de "fallidas" (que son los fallos
    # al SUBIR). Sin ellas el ciclo del 08/09 registro "0 fichas generadas,
    # 1 publicada, 0 fallidas" y no marco error, cuando en realidad las 899
    # generaciones habian fallado con HTTP 401 de DeepSeek. Un dia entero
    # perdido que parecia normal en la bitacora.
    res = {"generadas": 0, "publicadas": 0, "fallidas": 0,
           "gen_pedidas": 0, "gen_fallidas": 0, "errors": []}

    pendientes = 0
    try:
        conn = db.get_connection()
        cur = conn.cursor()
        db.execute_query(cur, f"SELECT COUNT(*) FROM {TABLA} WHERE estado='generado'")
        pendientes = int(cur.fetchone()[0])
        conn.close()
    except Exception as e:
        res["errors"].append(f"contar pendientes: {str(e)[:120]}")

    # Solo se generan las que faltan para llegar al tope: si quedaron fichas
    # sin subir de ayer, se suben esas primero en vez de fabricar de mas.
    faltan = max(0, sa.TOPE_DIARIO - pendientes)
    if faltan:
        try:
            g = await _a.to_thread(generar_fichas, faltan)
            res["generadas"] = g.get("generadas", 0)
            res["gen_pedidas"] = g.get("total", 0)
            res["gen_fallidas"] = g.get("fallidas", 0)
            res["errors"] += (g.get("errors") or [])[:3]
        except Exception as e:
            res["gen_pedidas"] = faltan
            res["gen_fallidas"] = faltan
            res["errors"].append(f"generar: {type(e).__name__}: {str(e)[:120]}")

    try:
        p = await _a.to_thread(publicar, sa.TOPE_DIARIO, False)
        res["publicadas"] = p.get("publicados", 0)
        res["fallidas"] = p.get("fallidos", 0)
        res["errors"] += (p.get("errors") or [])[:3]
    except Exception as e:
        res["errors"].append(f"publicar: {type(e).__name__}: {str(e)[:120]}")
    return res


async def _cron_loop():
    import asyncio as _a
    from datetime import timedelta
    print(f"[ShopifyPubCron] Arrancado, a las {HORA_PUBLICAR}:00")
    ultimo_dia = None
    while _cron_state["enabled"]:
        try:
            hoy = datetime.now().date()
            if datetime.now().hour == HORA_PUBLICAR and ultimo_dia != hoy:
                r = await _ciclo_publicacion()
                ultimo_dia = hoy
                _cron_state["runs_total"] += 1
                _cron_state["generadas_total"] += r["generadas"]
                _cron_state["publicadas_total"] += r["publicadas"]
                _cron_state["last_run_at"] = datetime.now().isoformat()
                # Generar en seco (se pidieron fichas y no salio ni una) es
                # tan grave como no publicar: si no se marca, el ciclo pasa
                # por bueno y nadie mira. Paso 17 dias asi.
                gen_en_seco = bool(r["gen_pedidas"] and not r["generadas"])
                _cron_state["last_summary"] = (
                    f"{r['generadas']:,} fichas generadas"
                    + (f" de {r['gen_pedidas']:,} pedidas "
                       f"({r['gen_fallidas']:,} FALLARON)" if r["gen_fallidas"]
                       else "")
                    + f", {r['publicadas']:,} publicadas, "
                      f"{r['fallidas']:,} fallidas")
                _cron_state["errors"] += r["errors"]
                print(f"[ShopifyPubCron] {_cron_state['last_summary']}")
                _audit("cron_publicacion",
                       f"Ciclo diario de publicacion: {_cron_state['last_summary']}",
                       {k: r[k] for k in ("generadas", "publicadas", "fallidas",
                                          "gen_pedidas", "gen_fallidas")},
                       error=bool(gen_en_seco
                                  or (r["fallidas"] and not r["publicadas"])))
        except Exception as e:
            _cron_state["errors"].append(f"{type(e).__name__}: {e!r}"[:200])
            print(f"[ShopifyPubCron] fallo: {e!r}")
        # Se comprueba cada diez minutos si toca, en vez de dormir un dia
        # entero: asi un reinicio no salta la ventana de publicacion.
        for _ in range(600):
            if not _cron_state["enabled"]:
                break
            await _a.sleep(1)
    print("[ShopifyPubCron] Detenido")


def start_cron() -> bool:
    global _cron_task
    import asyncio as _a
    if _cron_task and not _cron_task.done():
        return False
    _cron_state["enabled"] = True
    _cron_state["errors"] = []
    try:
        _cron_task = _a.create_task(_cron_loop())
        return True
    except RuntimeError:
        _cron_state["enabled"] = False
        return False


def stop_cron() -> bool:
    if not _cron_state["enabled"]:
        return False
    _cron_state["enabled"] = False
    return True
