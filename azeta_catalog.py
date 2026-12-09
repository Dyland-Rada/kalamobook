"""
Carga del catalogo completo de AZETA al mirror.

AZETA expone su catalogo en un endpoint HTTP que devuelve un ZIP con un CSV
(separador `|`, 22 columnas). Medido el 02/10/2026: ZIP de 129 MB, CSV de
410 MB, 468.482 filas con ISBN valido. El encoding viene MEZCLADO —ver
_decodificar()— y el fichero se lee en streaming, nunca entero en memoria.

Cobertura medida del CSV:
  Titulo: 100%, Ean: 100%, Editorial: 100%, Precio S/IVA: 100%
  Autor: 97.7%, Idioma: 98.2%, Peso: 96.5%, Coleccion: 95.9%
  PVP: 92.4%, Tema: 73.5%, Paginas: 73.6%, Fecha edicion: 70.9%
  Ancho: 67.1%, Alto: 67.0%, Portada URL: 66.9%
  Encuadernacion: 60.7%, Sinopsis: 43.9% (promedio 847 chars)

Reuso las columnas cdl_* del mirror para los campos descriptivos (con
inferred_source='azeta_catalog'), y agrego azeta_price_eur / azeta_price_no_iva /
azeta_iva / azeta_codigo / azeta_fetched_at especificas.

NO push a Odoo desde aqui (eso es la Fase 2). Solo cargo al mirror.
"""
import asyncio
import os
import tempfile
import time
import zipfile
from datetime import datetime
from typing import Iterator

import aiohttp

import db

CATALOG_URL = "https://www.azetadistribuciones.es/servicios_web/csv_parcial.php"
# Credenciales solo en el entorno del servidor, nunca en el codigo.
AZETA_USER = os.environ.get("AZETA_USER", "")
AZETA_PASS = os.environ.get("AZETA_PASS", "")

CSV_COLUMNS = [
    "Titulo", "Autor", "Idioma", "Ean", "Codigo", "Editorial",
    "PrecioSIVA", "PVP", "iva", "Tema", "Coleccion", "Encuadernacion",
    "Alto", "Ancho", "Fecha_edicion", "Paginas", "Peso", "portada",
    "Sinopsis", "Fecha_servicio", "Ud_Venta", "Perm_Devolucion",
]

# Estado del job en memoria
catalog_job: dict | None = None


def get_catalog_status() -> dict:
    job = dict(catalog_job) if catalog_job else {"status": "idle"}
    job["azeta_books_in_mirror"] = _count_azeta_in_mirror()
    job["azeta_last_fetched"] = _last_azeta_fetched()
    if "errors" in job:
        job["errors"] = job["errors"][-10:]
    return job


def stop_catalog_sync():
    global catalog_job
    if catalog_job and catalog_job.get("status") == "running":
        catalog_job["status"] = "stopped"
        return True
    return False


def _count_azeta_in_mirror() -> int:
    """Cuantos libros del mirror tienen azeta_fetched_at NOT NULL."""
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        db.execute_query(cur,
            "SELECT COUNT(*) FROM odoo_books_mirror WHERE azeta_fetched_at IS NOT NULL")
        return cur.fetchone()[0]
    except Exception:
        return 0
    finally:
        conn.close()


def _last_azeta_fetched() -> str | None:
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        db.execute_query(cur,
            "SELECT MAX(azeta_fetched_at) FROM odoo_books_mirror")
        row = cur.fetchone()
        if row and row[0]:
            return str(row[0])
    except Exception:
        pass
    finally:
        conn.close()
    return None


def _normalize_int(v: str) -> int | None:
    """Parsea str a int. Devuelve None si vacio o invalido."""
    if not v:
        return None
    s = v.strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def _normalize_float(v: str) -> float | None:
    if not v:
        return None
    s = v.strip().replace(",", ".")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _format_date_yyyymmdd(v: str) -> str | None:
    """Convierte '20150301' a '01/03/2015' (formato CDL para compat)."""
    if not v or len(v.strip()) != 8 or not v.strip().isdigit():
        return None
    s = v.strip()
    return f"{s[6:8]}/{s[4:6]}/{s[:4]}"


def _format_dim(v: str) -> str | None:
    """Convierte '230' (mm) a '23.0 cm' (formato CDL)."""
    n = _normalize_int(v)
    if n is None or n <= 0:
        return None
    return f"{n / 10:.1f} cm"


def _format_weight(v: str) -> str | None:
    """Convierte '557' (gramos) a '557.0 gr'."""
    n = _normalize_int(v)
    if n is None or n <= 0:
        return None
    return f"{n}.0 gr"


def _split_categories(tema: str) -> list[str]:
    """Tema viene como 'CAT1#CAT2#CAT3'. Devuelve lista limpia."""
    if not tema:
        return []
    parts = [p.strip() for p in tema.split("#") if p.strip()]
    # Dedup manteniendo orden, max 5 (compat con scraper)
    seen = set()
    out = []
    for p in parts:
        if p not in seen:
            seen.add(p)
            out.append(p)
        if len(out) >= 5:
            break
    return out


def _parse_row(parts: list[str]) -> dict | None:
    """Convierte una fila del CSV a dict listo para UPSERT."""
    if len(parts) < 22:
        return None
    raw = dict(zip(CSV_COLUMNS, parts))

    isbn = (raw.get("Ean") or "").strip()
    if not isbn or not isbn.isdigit() or len(isbn) not in (10, 13):
        return None

    return {
        "isbn": isbn,
        "title": (raw.get("Titulo") or "").strip()[:500],
        "author": (raw.get("Autor") or "").strip()[:200],
        "language": (raw.get("Idioma") or "").strip()[:20],
        "codigo": (raw.get("Codigo") or "").strip()[:50],
        "editorial": (raw.get("Editorial") or "").strip()[:200],
        "price_no_iva": _normalize_float(raw.get("PrecioSIVA") or ""),
        "price_eur": _normalize_float(raw.get("PVP") or ""),
        "iva": _normalize_int(raw.get("iva") or ""),
        "categories": _split_categories(raw.get("Tema") or ""),
        "collection": (raw.get("Coleccion") or "").strip()[:200],
        "binding": (raw.get("Encuadernacion") or "").strip()[:50],
        "height": _format_dim(raw.get("Alto") or ""),
        "width": _format_dim(raw.get("Ancho") or ""),
        "release_date": _format_date_yyyymmdd(raw.get("Fecha_edicion") or ""),
        "pages": (raw.get("Paginas") or "").strip(),
        "weight": _format_weight(raw.get("Peso") or ""),
        "image_url": (raw.get("portada") or "").strip()[:500],
        "description": (raw.get("Sinopsis") or "").strip()[:5000],
    }


async def download_catalog_zip(destino: str) -> int:
    """
    Descarga el ZIP del catalogo AZETA a un fichero. Devuelve los bytes escritos.

    Va a disco y no a memoria a proposito: el ZIP son 129 MB y el CSV de dentro
    410 MB. Cargando todo en RAM el proceso llegaba a 1,3 GB y el contenedor lo
    mataba, asi que el panel enseñaba "error" sin mensaje — ningun except salta
    cuando al proceso lo mata el OOM killer. Desde el 08/09/2026 no completaba
    una sola vuelta por esto.
    """
    timeout = aiohttp.ClientTimeout(total=1800)
    params = {"user": AZETA_USER, "password": AZETA_PASS}
    escritos = 0
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(CATALOG_URL, params=params) as resp:
            if resp.status != 200:
                raise RuntimeError(f"AZETA catalog HTTP {resp.status}")
            with open(destino, "wb") as f:
                async for trozo in resp.content.iter_chunked(1 << 20):
                    f.write(trozo)
                    escritos += len(trozo)
    return escritos


def _decodificar(campo: bytes) -> str:
    """
    El CSV de AZETA mezcla las dos codificaciones, y no por filas: en la misma
    linea el Titulo puede venir en latin-1 y la Editorial en UTF-8. Medido sobre
    el catalogo del 02/10/2026: 51.634 filas mezcladas de las primeras 200.000.
    Por eso se decide campo a campo y no de una vez.

    Forzar latin-1 a todo —lo que se hacia— dejaba "Educación" como
    "EducaciÃ³n" en el 48% del catalogo.

    UTF-8 primero porque es el unico que falla cuando no le toca; latin-1 acepta
    cualquier byte, asi que probarlo antes se tragaria los acentos del otro.
    """
    try:
        return campo.decode("utf-8")
    except UnicodeDecodeError:
        return campo.decode("latin-1")


def iter_csv_from_zip(zip_path: str) -> Iterator[dict]:
    """Generator que yield un dict por fila valida del CSV."""
    with zipfile.ZipFile(zip_path) as zf:
        for name in zf.namelist():
            if not name.lower().endswith(".csv"):
                continue
            with zf.open(name) as f:
                next(f, None)              # cabecera
                for ln in f:               # linea a linea segun se descomprime
                    partes = [_decodificar(c)
                              for c in ln.rstrip(b"\r\n").split(b"|")]
                    row = _parse_row(partes)
                    if row:
                        yield row
            return  # solo procesamos el primer CSV
        # Si llegamos aqui, no habia CSV en el ZIP
        raise RuntimeError("No se encontro ningun .csv dentro del ZIP")


def upsert_to_mirror_batch(rows: list[dict]) -> dict:
    """UPSERT batch al mirror. Solo actualiza libros que YA estan en
    odoo_books_mirror (cruce por barcode = isbn).
    Devuelve {updated, skipped_not_in_mirror}.
    """
    if not rows:
        return {"updated": 0, "skipped_not_in_mirror": 0}

    conn = db.get_connection()
    cur = conn.cursor()
    updated = 0
    skipped = 0

    try:
        for r in rows:
            cats = r.get("categories") or []
            cats_str = " > ".join(cats) if cats else None

            # UPDATE solo si existe la fila en mirror (no creamos libros nuevos)
            sql = """
                UPDATE odoo_books_mirror
                SET cdl_author        = COALESCE(NULLIF(cdl_author, ''),        ?),
                    cdl_editorial     = COALESCE(NULLIF(cdl_editorial, ''),     ?),
                    cdl_image_url     = COALESCE(NULLIF(cdl_image_url, ''),     ?),
                    cdl_weight        = COALESCE(NULLIF(cdl_weight, ''),        ?),
                    cdl_height        = COALESCE(NULLIF(cdl_height, ''),        ?),
                    cdl_width         = COALESCE(NULLIF(cdl_width, ''),         ?),
                    cdl_binding       = COALESCE(NULLIF(cdl_binding, ''),       ?),
                    cdl_collection    = COALESCE(NULLIF(cdl_collection, ''),    ?),
                    cdl_pages         = COALESCE(NULLIF(cdl_pages, ''),         ?),
                    cdl_release_date  = COALESCE(NULLIF(cdl_release_date, ''),  ?),
                    cdl_language      = COALESCE(NULLIF(cdl_language, ''),      ?),
                    description       = COALESCE(NULLIF(description, ''),       ?),
                    inferred_categories = COALESCE(NULLIF(inferred_categories, ''), ?),
                    inferred_source   = CASE
                        WHEN (inferred_categories IS NULL OR inferred_categories = '')
                             AND ? IS NOT NULL THEN 'azeta_catalog'
                        ELSE inferred_source
                    END,
                    azeta_price_eur    = ?,
                    azeta_price_no_iva = ?,
                    azeta_iva          = ?,
                    azeta_codigo       = COALESCE(NULLIF(azeta_codigo, ''), ?),
                    azeta_fetched_at   = CURRENT_TIMESTAMP
                WHERE barcode = ?
            """
            params = (
                r.get("author"), r.get("editorial"), r.get("image_url"),
                r.get("weight"), r.get("height"), r.get("width"),
                r.get("binding"), r.get("collection"), r.get("pages"),
                r.get("release_date"), r.get("language"),
                r.get("description"),
                cats_str, cats_str,  # ON ... IS NOT NULL en inferred_source
                r.get("price_eur"), r.get("price_no_iva"), r.get("iva"),
                r.get("codigo"),
                r["isbn"],
            )
            db.execute_query(cur, sql, params)
            # En psycopg2 + Postgres, cur.rowcount es el numero de filas afectadas
            if cur.rowcount and cur.rowcount > 0:
                updated += 1
            else:
                skipped += 1

        # Ademas del mirror, reflejar el precio del catalogo en
        # libros_proveedor para AZETA (proveedor_id=1), asi el stock de
        # AZETA nunca vuelve a salir "sin precio". Batch en una sola llamada
        # (execute_values). NO tocamos actualizado_en: el precio de AZETA
        # llega a Odoo via el mirror, no via este cursor de sync.
        if db.IS_POSTGRES:
            price_rows = [
                (r["isbn"], r["price_eur"], r.get("price_no_iva"), r.get("iva"))
                for r in rows if r.get("price_eur") and r["price_eur"] > 0
            ]
            if price_rows:
                from psycopg2.extras import execute_values
                execute_values(cur, """
                    UPDATE libros_proveedor a SET
                        precio_con_iva = v.p, precio_sin_iva = v.ps,
                        pct_iva = v.iva, fecha_precio = NOW()
                    FROM (VALUES %s) AS v(isbn, p, ps, iva)
                    WHERE a.proveedor_id = 1 AND a.isbn = v.isbn
                      AND a.precio_con_iva IS DISTINCT FROM v.p
                """, price_rows, template="(%s,%s,%s,%s)",
                    page_size=len(price_rows))

        conn.commit()
    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        raise
    finally:
        conn.close()

    return {"updated": updated, "skipped_not_in_mirror": skipped}


async def run_catalog_sync(batch_size: int = 500) -> dict:
    """
    Job completo:
      1. Descarga ZIP
      2. Parsea CSV
      3. UPSERT al mirror en batches
    """
    global catalog_job
    catalog_job = {
        "status": "running",
        "started_at": datetime.now().isoformat(),
        "stage": "starting",
        "downloaded_bytes": 0,
        "rows_parsed": 0,
        "rows_invalid": 0,
        "updated": 0,
        "skipped_not_in_mirror": 0,
        "elapsed_download_s": 0,
        "elapsed_parse_s": 0,
        "elapsed_upsert_s": 0,
        "errors": [],
    }
    job = catalog_job
    t_start = time.monotonic()

    zip_path = os.path.join(tempfile.gettempdir(), "azeta_catalogo.zip")

    try:
        # 1. Descarga ZIP
        job["stage"] = "downloading"
        print("[AZETACat] Descargando catalogo ZIP...")
        t0 = time.monotonic()
        descargados = await download_catalog_zip(zip_path)
        job["elapsed_download_s"] = round(time.monotonic() - t0, 2)
        job["downloaded_bytes"] = descargados
        print(f"[AZETACat] Descargado: {descargados:,} bytes en {job['elapsed_download_s']}s")

        # 2. Parse + batch UPSERT
        job["stage"] = "processing"
        batch: list[dict] = []
        rows_parsed = 0
        t_parse_start = time.monotonic()
        t_upsert_total = 0.0

        for row in iter_csv_from_zip(zip_path):
            if job["status"] != "running":
                print("[AZETACat] Detenido por usuario")
                break
            rows_parsed += 1
            batch.append(row)
            if len(batch) >= batch_size:
                t_u = time.monotonic()
                try:
                    res = upsert_to_mirror_batch(batch)
                    job["updated"] += res["updated"]
                    job["skipped_not_in_mirror"] += res["skipped_not_in_mirror"]
                except Exception as e:
                    job["errors"].append(f"batch @ {rows_parsed}: {type(e).__name__}: {str(e)[:120]}")
                t_upsert_total += time.monotonic() - t_u
                batch = []
                if rows_parsed % 10000 == 0:
                    print(f"[AZETACat] {rows_parsed:,} filas procesadas "
                          f"(upd:{job['updated']} skip:{job['skipped_not_in_mirror']})")

        # Flush ultimo batch
        if batch and job["status"] == "running":
            t_u = time.monotonic()
            try:
                res = upsert_to_mirror_batch(batch)
                job["updated"] += res["updated"]
                job["skipped_not_in_mirror"] += res["skipped_not_in_mirror"]
            except Exception as e:
                job["errors"].append(f"final batch: {type(e).__name__}: {str(e)[:120]}")
            t_upsert_total += time.monotonic() - t_u

        job["rows_parsed"] = rows_parsed
        job["elapsed_parse_s"] = round(time.monotonic() - t_parse_start - t_upsert_total, 2)
        job["elapsed_upsert_s"] = round(t_upsert_total, 2)
        job["elapsed_total_s"] = round(time.monotonic() - t_start, 2)
        job["stage"] = "done"

        if job["status"] == "running":
            job["status"] = "completed"
        print(f"[AZETACat] DONE: parsed={rows_parsed:,} upd={job['updated']:,} "
              f"skip={job['skipped_not_in_mirror']:,} en {job['elapsed_total_s']}s")
    except Exception as e:
        job["status"] = "error"
        err = f"{type(e).__name__}: {e!r}"
        job["errors"].append(err[:300])
        print(f"[AZETACat] Fatal: {err}")
    finally:
        # El ZIP ocupa 129 MB: si se queda, a la quinta vuelta no hay disco.
        try:
            os.remove(zip_path)
        except OSError:
            pass

    return job


# ─── Cron del catalogo ────────────────────────────────────────────────
# Hasta el 08/10/2026 esto no existia: la carga del catalogo solo corria si
# alguien le daba al boton del panel. Estuvo congelada 30 dias —del 08/09 al
# 08/10— sin que saltara ninguna alarma, porque el vigilante tampoco la mira.
# El stock si tenia su reloj horario; la ficha del libro no tenia ninguno.
CRON_INTERVAL_S = int(os.environ.get("AZETA_CATALOG_CRON_INTERVAL_S", str(24 * 3600)))

_cron_task = None
_cron_state: dict = {
    "enabled": False,
    "interval_s": CRON_INTERVAL_S,
    "last_run_at": None,
    "last_run_status": None,
    "last_summary": None,
    "next_run_at": None,
    "runs_total": 0,
    "errors": [],
}


def get_cron_status() -> dict:
    out = dict(_cron_state)
    out["errors"] = out.get("errors", [])[-10:]
    out["task_running"] = bool(_cron_task and not _cron_task.done())
    out["azeta_last_fetched"] = _last_azeta_fetched()
    # Para que el vigilante distinga "parado porque se ha caido" de
    # "parado porque alguien lo apago": lo primero es un error, lo
    # segundo no, y confundirlos llena el parte de rojos falsos.
    out["apagado_por_config"] = os.environ.get(
        "AZETA_CATALOG_CRON_ENABLED", "1").lower() in ("0", "false", "no")
    return out


def _ciclo_en_su_hilo() -> dict:
    """
    Una vuelta completa, en un hilo aparte con su propio bucle.

    run_catalog_sync es `async def` pero su cuerpo NO lo es: descomprime,
    parsea 500.000 filas y lanza miles de UPSERT sin un solo await. Esperarla
    desde el bucle de uvicorn lo deja bloqueado durante horas.

    Paso el 13/10/2026: el panel entero dejo de responder —el proxy negociaba
    el TLS y la aplicacion no contestaba nada, ni /login— y hubo que apagar
    el cron a mano para levantarlo. El endpoint manual siempre lo lanzo en su
    propio hilo; este cron, recien escrito, no. Aqui se iguala.
    """
    bucle = asyncio.new_event_loop()
    asyncio.set_event_loop(bucle)
    try:
        return bucle.run_until_complete(run_catalog_sync())
    finally:
        bucle.close()


async def _cron_loop():
    from datetime import timedelta
    print(f"[AZETACatCron] Arrancado, intervalo {_cron_state['interval_s']}s")
    while _cron_state["enabled"]:
        try:
            # El bucle arranca con la app, asi que sin esto CADA despliegue
            # dispararia una descarga de 192 MB y una carga de horas. Si la
            # ultima es mas joven que el intervalo, se espera a que toque.
            ultima = _last_azeta_fetched()
            if ultima:
                try:
                    edad = (datetime.now()
                            - datetime.fromisoformat(str(ultima)[:19])).total_seconds()
                except (TypeError, ValueError):
                    edad = None
                if edad is not None and 0 <= edad < _cron_state["interval_s"]:
                    horas = edad / 3600
                    _cron_state["last_summary"] = (
                        f"saltada: el catalogo es de hace {horas:.1f} h")
                    print(f"[AZETACatCron] Salto esta vuelta: "
                          f"cargado hace {horas:.1f} h")
                    _cron_state["next_run_at"] = (
                        datetime.now() + timedelta(
                            seconds=_cron_state["interval_s"] - edad)).isoformat()
                    for _ in range(int(_cron_state["interval_s"] - edad)):
                        if not _cron_state["enabled"]:
                            break
                        await asyncio.sleep(1)
                    continue

            res = await asyncio.to_thread(_ciclo_en_su_hilo)
            _cron_state["last_run_at"] = datetime.now().isoformat()
            _cron_state["last_run_status"] = res.get("status")
            _cron_state["last_summary"] = (
                f"{res.get('rows_parsed', 0):,} filas, "
                f"{res.get('updated', 0):,} actualizados")
            _cron_state["runs_total"] += 1
            if res.get("errors"):
                _cron_state["errors"] += res["errors"][:3]
            print(f"[AZETACatCron] Run #{_cron_state['runs_total']}: "
                  f"{res.get('status')} {_cron_state['last_summary']}")
        except Exception as e:
            _cron_state["last_run_status"] = "error"
            _cron_state["errors"].append(f"{type(e).__name__}: {e!r}"[:300])
            print(f"[AZETACatCron] Fatal: {e!r}")

        _cron_state["next_run_at"] = (
            datetime.now() + timedelta(seconds=_cron_state["interval_s"])
        ).isoformat()
        # Se duerme de segundo en segundo para que un stop se note enseguida
        # y no haya que esperar a que venza el intervalo entero.
        for _ in range(_cron_state["interval_s"]):
            if not _cron_state["enabled"]:
                break
            await asyncio.sleep(1)
    print("[AZETACatCron] Detenido")
    _cron_state["next_run_at"] = None


def start_cron() -> bool:
    """
    Arranca el reloj, salvo que AZETA_CATALOG_CRON_ENABLED lo prohiba.

    La comprobacion se repite aqui, y no solo en el arranque de la app, por
    el vigilante: re-arranca cualquier cron que encuentre parado, asi que sin
    esto apagarlo por variable no servia de nada —volveria solo en la
    siguiente ronda, cada 12 horas—. El interruptor tiene que ganar siempre.
    """
    global _cron_task
    if os.environ.get("AZETA_CATALOG_CRON_ENABLED", "1").lower() in ("0", "false", "no"):
        print("[AZETACatCron] NO arranco: AZETA_CATALOG_CRON_ENABLED lo apaga")
        return False
    if _cron_task and not _cron_task.done():
        return False
    _cron_state["enabled"] = True
    _cron_state["errors"] = []
    try:
        _cron_task = asyncio.create_task(_cron_loop())
        return True
    except RuntimeError:
        _cron_state["enabled"] = False
        return False


def stop_cron() -> bool:
    if not _cron_state["enabled"]:
        return False
    _cron_state["enabled"] = False
    return True
