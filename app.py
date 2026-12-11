import sys
import asyncio
if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

from fastapi import FastAPI, Request, Form, Query, Body, BackgroundTasks, Depends, HTTPException, Header, UploadFile, File, status
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
# Las filas del catalogo publicable llevan fechas y Decimal, que JSONResponse
# no sabe serializar por su cuenta.
from fastapi.encoders import jsonable_encoder
from starlette.middleware.sessions import SessionMiddleware
from starlette.exceptions import HTTPException as StarletteHTTPException
import secrets
import os
import pandas as pd
import sqlite3
from fastapi.templating import Jinja2Templates
import uvicorn
from scraper import get_book_data, init_db
from bulk_scraper import (
    bulk_scrape, stop_job, get_job_status,
    get_categories, get_all_books, get_books_count,
    discover_categories,
)
import enrichment
import odoo_proveedores
from enrichment import (
    run_enrichment_job, stop_enrichment_job,
    get_enrichment_status, get_notfound_count,
    run_build_isbn_index_job, get_isbn_index_job_status,
    get_isbn_index_count,
    retry_notfound_books,
)
import db as dbmod

security = HTTPBasic(auto_error=False)
APP_USERNAME = os.environ.get("APP_USERNAME", "admin")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "admin123")

# Paths que son publicos (sin auth). El webhook de Telegram va aqui porque
# Telegram no manda credenciales; /login y /logout para poder autenticarse.
_PUBLIC_PATHS = {
    "/api/v1/notify/telegram-webhook",
    "/login",
    "/logout",
}


def _basic_ok(credentials: HTTPBasicCredentials | None) -> bool:
    if not credentials:
        return False
    u = secrets.compare_digest(credentials.username.encode("utf8"),
                               APP_USERNAME.encode("utf8"))
    p = secrets.compare_digest(credentials.password.encode("utf8"),
                               APP_PASSWORD.encode("utf8"))
    return bool(u and p)


def verify_credentials(
    request: Request,
    credentials: HTTPBasicCredentials | None = Depends(security),
):
    if request.url.path in _PUBLIC_PATHS:
        return "public"
    # 1) Sesion de navegador (login web)
    try:
        user = request.session.get("user")
    except Exception:
        user = None
    if user:
        return user
    # 2) HTTP Basic (n8n / API) — sin cambios, para no romper integraciones
    if _basic_ok(credentials):
        return credentials.username
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing or incorrect credentials",
        headers={"WWW-Authenticate": "Basic"},
    )

app = FastAPI(
    title="Kalamo — Panel de Operaciones",
    description="Panel de sincronización de stock y catálogo de Kalamo.",
    version="2.0.0",
    dependencies=[Depends(verify_credentials)],
)

# Sesion firmada para el login web (cookie). El Basic de /api sigue intacto.
app.add_middleware(
    SessionMiddleware,
    secret_key=os.environ.get("SESSION_SECRET", APP_PASSWORD + "-kalamo-session"),
    max_age=60 * 60 * 12,  # 12h
    same_site="lax",
    https_only=False,
)


@app.exception_handler(StarletteHTTPException)
async def _auth_redirect(request: Request, exc: StarletteHTTPException):
    """401 en navegacion HTML -> redirige al login (en vez del popup feo).
    En /api mantiene el 401 JSON para que n8n reciba el error normal."""
    if exc.status_code == 401:
        accept = request.headers.get("accept", "")
        if "text/html" in accept and not request.url.path.startswith("/api"):
            return RedirectResponse("/login", status_code=302)
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=getattr(exc, "headers", None) or {},
    )

# Setup templates for the web interface
templates = Jinja2Templates(directory="templates")


@app.middleware("http")
async def api_request_logger(request: Request, call_next):
    """
    Registra en api_request_log cada POST a /api/ (las ACCIONES: syncs,
    pushes, CEGALD, crones...). Los GET de polling no se registran (ruido).
    Visible en la tab Auditoria -> Peticiones API.
    """
    import time as _time
    is_action = request.method in ("POST", "DELETE", "PUT") and \
        request.url.path.startswith("/api/")
    body_snippet = ""
    if is_action:
        try:
            body_bytes = await request.body()  # Starlette lo cachea para el handler
            if body_bytes:
                body_snippet = body_bytes[:2000].decode("utf-8", errors="replace")
        except Exception:
            pass
    t0 = _time.monotonic()
    response = await call_next(request)
    if is_action:
        try:
            import base64
            import audit_log
            username = ""
            auth = request.headers.get("authorization", "")
            if auth.lower().startswith("basic "):
                try:
                    username = base64.b64decode(auth[6:]).decode(
                        "utf-8", errors="replace").split(":", 1)[0]
                except Exception:
                    pass
            client_ip = request.headers.get("x-forwarded-for",
                                            request.client.host if request.client else "")
            client_ip = client_ip.split(",")[0].strip()
            audit_log.log_api_request(
                method=request.method,
                path=request.url.path,
                query=str(request.url.query or ""),
                body=body_snippet,
                status_code=response.status_code,
                duration_ms=int((_time.monotonic() - t0) * 1000),
                client_ip=client_ip,
                username=username,
                user_agent=request.headers.get("user-agent", ""),
            )
        except Exception as e:
            print(f"[ApiLog] middleware FAIL: {e}")
    return response


@app.on_event("startup")
async def startup():
    # init_db() hace DDL sobre books. Si falla -tabla ocupada, lock_timeout,
    # catalogo tocado- NO puede tumbar el arranque: uvicorn sale con codigo 3
    # y Swarm entra en bucle de reinicios con el panel devolviendo 502.
    # Las tablas y columnas ya existen; esto es una red por si acaso.
    # El 07/09/2026 costo 45 min de panel caido, primero colgado esperando el
    # lock y luego reiniciandose en bucle cuando le puse el timeout.
    try:
        init_db()
    except Exception as e:
        print(f"[Startup] init_db FALLO (se sigue arrancando): "
              f"{type(e).__name__}: {e}")
    # Diagnostico de proxy pool — visible al instante en cualquier log viewer.
    from scraper import PROXY_POOL, PROXY_URL, parse_proxy
    print("=" * 60)
    print(f"[Startup] WORKER_NAME={os.environ.get('WORKER_NAME', '(unset)')}")
    if PROXY_POOL:
        valid = [p for p in PROXY_POOL if parse_proxy(p)]
        print(f"[Startup] PROXY_POOL: {len(valid)}/{len(PROXY_POOL)} proxies validos")
        for i, p in enumerate(valid[:3]):
            parsed = parse_proxy(p)
            print(f"[Startup]   #{i+1}: {parsed['server']}")
        if len(valid) > 3:
            print(f"[Startup]   ... y {len(valid) - 3} mas")
    elif PROXY_URL:
        print(f"[Startup] PROXY_URL (singular): {PROXY_URL}")
    else:
        print("[Startup] PROXY: NINGUNO — saliendo con IP directa del server")
    print("=" * 60)

    # Columnas de pausa de proveedores (idempotente)
    try:
        import proveedores_admin
        proveedores_admin.ensure_schema()
    except Exception as e:
        print(f"[Startup] proveedores ensure_schema FALLO: {type(e).__name__}: {e}")

    # Cron de precios: recalcula la referencia y escribe en Odoo lo que
    # suba. Nace encendido porque el problema que arregla es justamente
    # que nadie lanzaba el empuje a mano; se apaga con
    # KALAMO_PRECIOS_CRON_ENABLED=0.
    try:
        import pricing_engine as _pe
        if _pe.start_cron():
            print(f"[Startup] cron de precios ARRANCADO "
                  f"(cada {_pe.CRON_HORAS}h, solo subidas)")
        else:
            print("[Startup] cron de precios NO arrancado "
                  f"(apagado_por_config={_pe.get_cron_status().get('apagado_por_config')})")
    except Exception as e:
        print(f"[Startup] cron de precios FALLO: {type(e).__name__}: {e}")

    # Cron de precios de la tienda. Solo sube: los 10.049 que estan por
    # ENCIMA de la referencia -con importes multiplo de 47,50, sin
    # explicar- no se tocan hasta que alguien los mire.
    try:
        import shopify_precios as _sp
        if _sp.start_cron():
            print(f"[Startup] cron de precios Shopify ARRANCADO "
                  f"(cada {_sp.CRON_HORAS}h, solo subidas)")
        else:
            print("[Startup] cron de precios Shopify NO arrancado "
                  f"(apagado_por_config={_sp.get_cron_status().get('apagado_por_config')})")
    except Exception as e:
        print(f"[Startup] cron de precios Shopify FALLO: {type(e).__name__}: {e}")

    # Auto-arrancar el cron de stock AZETA si la env var lo pide
    if os.environ.get("AZETA_STOCK_CRON_ENABLED", "").lower() in ("1", "true", "yes"):
        try:
            import azeta_push_odoo
            if azeta_push_odoo.start_stock_cron():
                print(f"[Startup] AZETA stock cron AUTO-ARRANCADO "
                      f"(intervalo {azeta_push_odoo.CRON_INTERVAL_S}s)")
            else:
                print("[Startup] AZETA stock cron NO arrancado (ya activo)")
        except Exception as e:
            print(f"[Startup] AZETA stock cron FALLO: {type(e).__name__}: {e}")

    # Auto-arrancar el cron del sync SINLI si la env var lo pide
    if os.environ.get("SYNC_STOCK_CRON_ENABLED", "").lower() in ("1", "true", "yes"):
        try:
            import sync_stock_sinli
            if sync_stock_sinli.start_cron():
                print(f"[Startup] SINLI sync cron AUTO-ARRANCADO "
                      f"(intervalo {sync_stock_sinli.CRON_INTERVAL_S}s)")
            else:
                print("[Startup] SINLI sync cron NO arrancado (ya activo)")
        except Exception as e:
            print(f"[Startup] SINLI sync cron FALLO: {type(e).__name__}: {e}")

    # Estos dos van ENCENDIDOS salvo que se pidan apagar, al reves que los
    # demas. Son los que mantienen al dia lo que ve el cliente -la tienda y el
    # feed de marketplace- y tenerlos apagados por defecto ya costo caro: el
    # 24/08 el servidor se reinicio y el de Shopify no volvio porque su
    # variable no llegaba bien escrita, y nadie se entero hasta que se busco a
    # mano. Una funcion central del sistema no puede depender de que alguien
    # teclee una variable sin erratas.
    #
    # Para apagarlos: CATALOGO_CRON_ENABLED=0 / SHOPIFY_STOCK_CRON_ENABLED=0.
    def _cron_encendido(nombre: str) -> bool:
        return os.environ.get(nombre, "1").lower() not in ("0", "false", "no")

    # Refresco del catalogo publicable (lo lee el feed de marketplace). Sin
    # esto publica la foto del ultimo refresco manual: se quedo tres dias
    # parado del 21 al 24 de agosto.
    if _cron_encendido("CATALOGO_CRON_ENABLED"):
        try:
            import catalogo_publicable
            if catalogo_publicable.start_cron():
                print(f"[Startup] Catalogo publicable cron AUTO-ARRANCADO "
                      f"(cada {catalogo_publicable.CRON_INTERVAL_S}s)")
            else:
                print("[Startup] Catalogo publicable cron NO arrancado (ya activo)")
        except Exception as e:
            print(f"[Startup] Catalogo publicable cron FALLO: {type(e).__name__}: {e}")

    # Publicacion diaria de libros nuevos en Shopify. Tambien encendido por
    # defecto: del 7 al 21 de agosto no se publico nada porque dependia de
    # que alguien se acordara de entrar al panel.
    if _cron_encendido("SHOPIFY_PUB_CRON_ENABLED"):
        try:
            import shopify_pub
            if shopify_pub.start_cron():
                print(f"[Startup] Shopify publicacion cron AUTO-ARRANCADO "
                      f"(a las {shopify_pub.HORA_PUBLICAR}:00)")
            else:
                print("[Startup] Shopify publicacion cron NO arrancado (ya activo)")
        except Exception as e:
            print(f"[Startup] Shopify publicacion cron FALLO: {type(e).__name__}: {e}")

    # Sincronizacion de stock a Shopify.
    if _cron_encendido("SHOPIFY_STOCK_CRON_ENABLED"):
        try:
            import shopify_stock
            if shopify_stock.start_cron():
                print(f"[Startup] Shopify stock cron AUTO-ARRANCADO "
                      f"(cada {shopify_stock.CRON_INTERVAL_S}s, completa a las "
                      f"{shopify_stock.HORA_COMPLETA}:00)")
            else:
                print("[Startup] Shopify stock cron NO arrancado (ya activo)")
        except Exception as e:
            print(f"[Startup] Shopify stock cron FALLO: {type(e).__name__}: {e}")

    # Auto-arrancar el vigilante de salud
    # El vigilante tambien encendido por defecto: es quien levanta los crones
    # que se caen, asi que dejarlo apagado deja al resto sin red. Lleva desde
    # el 6 de agosto sin arrancar solo por su variable.
    if _cron_encendido("VIGILANTE_ENABLED"):
        try:
            import vigilante
            if vigilante.start_cron():
                print(f"[Startup] Vigilante AUTO-ARRANCADO "
                      f"(cada {vigilante.INTERVALO_S}s)")
        except Exception as e:
            print(f"[Startup] Vigilante FALLO: {type(e).__name__}: {e}")

    # El supervisor del enriquecedor. No es un cron de intervalo: vigila que
    # el trabajo no se quede caido habiendo cola. Estuvo parado del 09/06 al
    # 19/10/2026 sin que nadie se enterara, y mientras tanto se acumularon
    # 58.140 libros cuyo titulo era su codigo de barras -invendibles-. Va
    # encendido por defecto a proposito: apagarlo es lo que costo caro.
    if enrichment.CRON_ENABLED:
        try:
            if enrichment.start_cron():
                print(f"[Startup] Enriquecedor: supervisor AUTO-ARRANCADO "
                      f"(revisa cada {enrichment.CRON_INTERVAL_S}s)")
            else:
                print("[Startup] Enriquecedor: supervisor NO arrancado (ya activo)")
        except Exception as e:
            print(f"[Startup] Enriquecedor supervisor FALLO: {type(e).__name__}: {e}")

    # Que proveedor sirve cada libro (product.supplierinfo). Hasta el
    # 19/10/2026 solo corria a mano y por eso el campo llevaba meses a
    # medias: Grupo Anaya con cero relaciones y AZETA saliendo como
    # proveedor de sus libros.
    if odoo_proveedores.CRON_ENABLED:
        try:
            if odoo_proveedores.start_cron():
                print(f"[Startup] Proveedores en Odoo: cron AUTO-ARRANCADO "
                      f"(intervalo {odoo_proveedores.CRON_INTERVAL_S}s)")
            else:
                print("[Startup] Proveedores en Odoo: cron NO arrancado (ya activo)")
        except Exception as e:
            print(f"[Startup] Proveedores en Odoo FALLO: {type(e).__name__}: {e}")

    # Auto-arrancar el ciclo diario de libros nuevos (auto-scrape)
    if os.environ.get("AUTO_SCRAPE_CRON_ENABLED", "").lower() in ("1", "true", "yes"):
        try:
            import auto_scrape
            if auto_scrape.start_cron():
                print(f"[Startup] Auto-scrape cron AUTO-ARRANCADO "
                      f"(intervalo {auto_scrape.CRON_INTERVAL_S}s)")
            else:
                print("[Startup] Auto-scrape cron NO arrancado (ya activo)")
        except Exception as e:
            print(f"[Startup] Auto-scrape cron FALLO: {type(e).__name__}: {e}")

    # El catalogo de AZETA (titulo, autor, editorial, portada, sinopsis).
    # Va encendido por defecto, no detras de una variable como los de arriba:
    # no tenia reloj y estuvo 30 dias congelado sin que nadie se enterara.
    # Para apagarlo, AZETA_CATALOG_CRON_ENABLED=0.
    if os.environ.get("AZETA_CATALOG_CRON_ENABLED", "1").lower() not in ("0", "false", "no"):
        try:
            import azeta_catalog
            if azeta_catalog.start_cron():
                print(f"[Startup] Catalogo AZETA cron AUTO-ARRANCADO "
                      f"(intervalo {azeta_catalog.CRON_INTERVAL_S}s)")
            else:
                print("[Startup] Catalogo AZETA cron NO arrancado (ya activo)")
        except Exception as e:
            print(f"[Startup] Catalogo AZETA cron FALLO: {type(e).__name__}: {e}")

    # El feed de descuentos que AZETA deja en el SFTP. Un fichero al dia.
    # Solo arranca si hay credencial configurada; sin ella no tiene sentido.
    if os.environ.get("AZETA_FEED_CRON_ENABLED", "1").lower() not in ("0", "false", "no"):
        try:
            import azeta_feed
            if azeta_feed.start_cron():
                print(f"[Startup] Feed descuentos AZETA cron AUTO-ARRANCADO "
                      f"(intervalo {azeta_feed.CRON_INTERVAL_S}s)")
            else:
                print("[Startup] Feed descuentos AZETA cron NO arrancado "
                      "(ya activo, o falta AZETA_SFTP_PASS)")
        except Exception as e:
            print(f"[Startup] Feed descuentos AZETA cron FALLO: {type(e).__name__}: {e}")


# ─── Web Interface (HTML) ────────────────────────────────────────────

@app.get("/login", response_class=HTMLResponse, include_in_schema=False)
async def login_page(request: Request):
    """Pantalla de login (publica). Si ya hay sesion, va al panel."""
    if request.session.get("user"):
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse(request, "login.html", {"error": None})


@app.post("/login", response_class=HTMLResponse, include_in_schema=False)
async def login_submit(request: Request,
                       username: str = Form(...), password: str = Form(...)):
    """Valida credenciales y abre sesion de navegador."""
    u = secrets.compare_digest(username.encode("utf8"), APP_USERNAME.encode("utf8"))
    p = secrets.compare_digest(password.encode("utf8"), APP_PASSWORD.encode("utf8"))
    if u and p:
        request.session["user"] = username
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse(
        request, "login.html",
        {"error": "Usuario o contraseña incorrectos."}, status_code=401)


@app.get("/logout", include_in_schema=False)
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=302)


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def read_root(request: Request):
    """Render the web search interface."""
    return templates.TemplateResponse(request, "index.html")


@app.post("/search", response_class=HTMLResponse, include_in_schema=False)
async def search_book_html(request: Request, query: str = Form(...)):
    """HTML form search (used by the web interface)."""
    print(f"Web Search Request: {query}")
    try:
        data = await get_book_data(query)
        if data:
            return templates.TemplateResponse(request, "index.html", {"result": data})
        else:
            return templates.TemplateResponse(request, "index.html", {"result": {"error": f"No se encontraron resultados para: {query}"}})
    except Exception as e:
        return templates.TemplateResponse(request, "index.html", {"result": {"error": f"Ocurrió un error: {str(e)}"}})


# ─── REST API — Single Book Search ───────────────────────────────────

@app.get(
    "/api/v1/books",
    summary="Buscar libro",
    description="Busca un libro por ISBN o nombre.",
    tags=["Libros"],
)
async def search_book_api(
    q: str = Query(
        ...,
        description="ISBN o nombre del libro",
        min_length=1,
        examples=["9788499899619", "Dune", "Cien años de soledad"],
    )
):
    """Buscar libro por ISBN o nombre."""
    print(f"API Search Request: {q}")
    try:
        data = await get_book_data(q)
        if not data:
            return JSONResponse(status_code=404, content={"status": "error", "message": f"No se encontraron resultados para: {q}"})

        book = {
            "title": data.get("title", ""), "author": data.get("author", ""),
            "editorial": data.get("editorial", ""), "isbn": data.get("isbn", ""),
            "price": data.get("price", ""), "original_price": data.get("original_price", ""),
            "discount": data.get("discount", ""), "description": data.get("description", ""),
            "translator": data.get("translator", ""), "illustrator": data.get("illustrator", ""),
            "language": data.get("language", ""), "pages": data.get("pages", ""),
            "reading_time": data.get("reading_time", ""), "binding": data.get("binding", ""),
            "release_date": data.get("release_date", ""), "edition_year": data.get("edition_year", ""),
            "edition_place": data.get("edition_place", ""), "collection": data.get("collection", ""),
            "dimensions": {"height": data.get("height", ""), "width": data.get("width", ""), "weight": data.get("weight", "")},
            "origin": data.get("origin", ""), "url": data.get("url", ""), "image_url": data.get("image_url", ""),
        }
        return {"status": "success", "data": book}

    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": f"Error interno: {str(e)}"})


# ─── REST API — Bulk Scraping ────────────────────────────────────────

@app.get("/api/v1/bulk/categories", tags=["Scraping Masivo"])
async def list_categories():
    """Lista de categorías disponibles para scraping masivo."""
    return JSONResponse(content={"categories": get_categories()})


@app.post("/api/v1/bulk/discover-categories", tags=["Scraping Masivo"])
async def api_discover_categories():
    """Descubre dinámicamente todas las categorías desde casadellibro.com/libros.
    Actualiza el catálogo interno con categorías nuevas encontradas."""
    discovered = await discover_categories()
    return JSONResponse(content={
        "discovered": len(discovered),
        "categories": discovered,
        "total_registered": len(get_categories()),
    })


@app.post("/api/v1/bulk/start", tags=["Scraping Masivo"])
async def start_bulk_scrape(
    category: str = Query(..., description="Key de la categoría a scrapear"),
    max_books: int = Query(None, description="Máximo de libros a scrapear (None = todos)", ge=1),
):
    """Inicia un job de scraping masivo en background.
    En modo 'all' se hace round-robin infinito: avanza N páginas en cada categoría
    por ronda y rota hasta agotar todas. bulk_scrape se encarga de descubrir
    subcategorías al inicio."""
    cats = {c["key"] for c in get_categories()}
    if category not in cats:
        return JSONResponse(status_code=400, content={"status": "error", "message": f"Categoría '{category}' no encontrada."})

    import threading
    import sys

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(bulk_scrape(category, max_books))
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()

    # Wait briefly for the job_id to be created
    await asyncio.sleep(2)

    # Find the job that was just created
    from bulk_scraper import active_jobs
    latest_job = None
    for jid, job in active_jobs.items():
        if job["category_key"] == category and job["status"] == "running":
            latest_job = job
            break

    if latest_job:
        return JSONResponse(content={"status": "started", "job_id": latest_job["id"]})
    else:
        return JSONResponse(status_code=500, content={"status": "error", "message": "No se pudo iniciar el job."})


@app.get("/api/v1/bulk/status/{job_id}", tags=["Scraping Masivo"])
async def bulk_status(job_id: str):
    """Estado actual de un job de scraping masivo."""
    status = get_job_status(job_id)
    if not status:
        return JSONResponse(status_code=404, content={"status": "error", "message": "Job no encontrado."})
    # Return a safe copy (limit errors list)
    safe = {**status, "errors": status["errors"][-5:]}
    return JSONResponse(content=safe)


@app.post("/api/v1/bulk/stop/{job_id}", tags=["Scraping Masivo"])
async def stop_bulk_scrape(job_id: str):
    """Detiene un job de scraping masivo."""
    if stop_job(job_id):
        return JSONResponse(content={"status": "stopped", "job_id": job_id})
    return JSONResponse(status_code=400, content={"status": "error", "message": "Job no está corriendo o no existe."})


# ─── REST API — Book Library ─────────────────────────────────────────

@app.get("/api/v1/library", tags=["Biblioteca"])
async def list_books(
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    search: str = Query("", description="Filtrar por título, autor o ISBN"),
):
    """Lista todos los libros guardados en la BD con paginación."""
    result = get_all_books(page=page, per_page=per_page, search=search)
    return result


@app.get("/api/v1/library/count", tags=["Biblioteca"])
async def books_count():
    """Cantidad total de libros en la BD."""
    return JSONResponse(content={"count": get_books_count()})


@app.get("/api/v1/library/export", tags=["Biblioteca"])
async def export_library(background_tasks: BackgroundTasks):
    """Exporta toda la biblioteca a un archivo Excel (.xlsx)."""
    file_path = "biblioteca_export.xlsx"
    try:
        import db
        conn = db.get_connection()
        df = pd.read_sql_query("SELECT * FROM books", conn)
        conn.close()
        
        df.to_excel(file_path, index=False)
        
        background_tasks.add_task(lambda: os.remove(file_path) if os.path.exists(file_path) else None)
        
        return FileResponse(
            path=file_path,
            filename="Biblioteca_CasaDelLibro.xlsx",
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": f"Error exportando Excel: {e}"})


# ─── REST API — Odoo Enrichment ──────────────────────────────────────

@app.post("/api/v1/odoo/sync/start", tags=["Odoo"])
async def odoo_sync_start():
    """Inicia el job de enriquecimiento de Odoo en background.
    Lee libros sin description_sale del Odoo, scrapea en CDL, y escribe
    HTML enriquecido en el campo `description` del producto."""
    import threading
    import sys

    status = get_enrichment_status()
    if status.get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error",
            "message": "Ya hay un job de enriquecimiento corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(run_enrichment_job())
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    await asyncio.sleep(1)
    return JSONResponse(content={"status": "started"})


@app.post("/api/v1/odoo/sync/stop", tags=["Odoo"])
async def odoo_sync_stop():
    """Detiene el job de enriquecimiento en curso (los workers terminan su tarea actual)."""
    if stop_enrichment_job():
        return JSONResponse(content={"status": "stopped"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No hay job corriendo."
    })


@app.get("/api/v1/odoo/sync/status", tags=["Odoo"])
async def odoo_sync_status():
    """Estado del job de enriquecimiento + conteos de la cola."""
    return JSONResponse(content=get_enrichment_status())


@app.get("/api/v1/odoo/proveedores/estado", tags=["Odoo"])
async def odoo_prov_estado():
    """Estado del relleno de product.supplierinfo y de su cron."""
    return JSONResponse(content={
        "job": odoo_proveedores.get_status(),
        "cron": odoo_proveedores.get_cron_status()})


@app.post("/api/v1/odoo/proveedores/sincronizar", tags=["Odoo"])
async def odoo_prov_sincronizar(
    dry_run: bool = Query(True, description="en seco no escribe nada"),
    limite: int | None = Query(None),
):
    """
    Anade a Odoo las relaciones libro-proveedor que falten. Nunca borra.
    Empezar siempre en seco: dice cuantas crearia y cuantas sobran.
    """
    if odoo_proveedores.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay una sincronizacion en marcha."})
    import asyncio as _a
    _a.create_task(odoo_proveedores.sincronizar(dry_run=dry_run, limite=limite))
    return JSONResponse(content={"status": "started", "dry_run": dry_run})


@app.post("/api/v1/odoo/proveedores/cron/start", tags=["Odoo"])
async def odoo_prov_cron_start():
    if odoo_proveedores.start_cron():
        return JSONResponse(content={"status": "started",
                                     "cron": odoo_proveedores.get_cron_status()})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "Ya estaba activo."})


@app.post("/api/v1/odoo/proveedores/cron/stop", tags=["Odoo"])
async def odoo_prov_cron_stop():
    if odoo_proveedores.stop_cron():
        return JSONResponse(content={"status": "stopped"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No estaba activo."})


@app.get("/api/v1/odoo/sync/cron/status", tags=["Odoo"])
async def odoo_sync_cron_status():
    """Estado del supervisor: cuantas veces ha tenido que levantar el job."""
    return JSONResponse(content=enrichment.get_cron_status())


@app.post("/api/v1/odoo/sync/cron/start", tags=["Odoo"])
async def odoo_sync_cron_start():
    """Enciende el supervisor del enriquecedor."""
    if enrichment.start_cron():
        return JSONResponse(content={"status": "started",
                                     "cron": enrichment.get_cron_status()})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "Ya estaba activo."})


@app.post("/api/v1/odoo/sync/cron/stop", tags=["Odoo"])
async def odoo_sync_cron_stop():
    """
    Apaga el supervisor. Ojo: sin el, si el job se cae -o se despliega- no
    lo levanta nadie, que es justo lo que paso entre junio y octubre de 2026.
    """
    if enrichment.stop_cron():
        return JSONResponse(content={"status": "stopped"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No estaba activo."})


@app.get("/api/v1/odoo/notfound/count", tags=["Odoo"])
async def odoo_notfound_count():
    return JSONResponse(content={"count": get_notfound_count()})


@app.post("/api/v1/odoo/notfound/retry", tags=["Odoo"])
async def odoo_notfound_retry(
    older_than_hours: int = Query(12, ge=0),
    limit: int = Query(50000, ge=1, le=500000),
):
    """
    Mueve libros marcados notfound de vuelta a la cola para reintento.
    Util tras un periodo de ban/throttle — muchos notfound son falsos.

    older_than_hours: solo libros marcados notfound hace mas de X horas
                     (default 12, evita recuperar los que acabamos de descartar).
    limit: max filas a mover de un golpe (default 50k).
    """
    try:
        n = retry_notfound_books(older_than_hours=older_than_hours, limit=limit)
        return JSONResponse(content={"status": "ok", "moved_to_pending": n})
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"
        })


# ─── REST API — Odoo Mirror (jala todos los libros a Postgres) ───────

@app.post("/api/v1/odoo/mirror/start", tags=["Odoo"])
async def odoo_mirror_start(
    only_pending: bool = Query(True, description="True = solo sin description_sale (~727k). False = todos (~1M)."),
    batch_size: int = Query(1000, ge=100, le=5000),
):
    """
    Arranca un job en background que espeja product.template a la tabla
    local odoo_books_mirror. Idempotente — re-ejecutar actualiza los
    registros existentes.
    Tiempo estimado: 15-40 min dependiendo del alcance y la salud de Odoo.
    """
    import threading
    import sys
    import odoo_mirror

    if odoo_mirror.get_mirror_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Mirror job ya está corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                odoo_mirror.run_mirror_job(only_pending=only_pending, batch_size=batch_size)
            )
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={
        "status": "started",
        "only_pending": only_pending,
        "batch_size": batch_size,
    })


@app.post("/api/v1/odoo/mirror/stop", tags=["Odoo"])
async def odoo_mirror_stop():
    import odoo_mirror
    if odoo_mirror.stop_mirror_job():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No hay mirror job corriendo."
    })


@app.get("/api/v1/odoo/mirror/status", tags=["Odoo"])
async def odoo_mirror_status():
    """Estado del job + cuantos libros tenemos espejados localmente."""
    import odoo_mirror
    return JSONResponse(content=odoo_mirror.get_mirror_status())


@app.post("/api/v1/odoo/mirror/suppliers-sync", tags=["Odoo"])
async def odoo_mirror_suppliers_sync(batch_size: int = Query(2000, ge=500, le=5000)):
    """
    Pulla product.supplierinfo + res.partner desde Odoo y espeja el vendor
    de cada libro en odoo_books_mirror.supplier_names. SOLO LECTURA en Odoo.
    Idempotente. Tarda ~5 min para ~200k libros con vendor cargado.
    """
    import threading
    import sys
    import odoo_mirror

    if odoo_mirror.get_suppliers_sync_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Sync de proveedores ya esta corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                odoo_mirror.sync_suppliers_from_odoo(batch_size=batch_size)
            )
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={"status": "started"})


@app.post("/api/v1/odoo/mirror/suppliers-sync-stop", tags=["Odoo"])
async def odoo_mirror_suppliers_sync_stop():
    import odoo_mirror
    if odoo_mirror.stop_suppliers_sync():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={"status": "error", "message": "No hay job corriendo."})


@app.get("/api/v1/odoo/mirror/suppliers-sync-status", tags=["Odoo"])
async def odoo_mirror_suppliers_sync_status():
    import odoo_mirror
    return JSONResponse(content=odoo_mirror.get_suppliers_sync_status())


@app.post("/api/v1/odoo/mirror/sync-categories", tags=["Odoo"])
async def odoo_mirror_sync_categories():
    """
    Pulla todas las product.public.category de Odoo y las cachea localmente.
    Tras esto, public_categ_ids -> public_categ_names se resuelven legibles.
    Si Odoo no tiene categorias asignadas a los libros, este endpoint no
    ayuda — usar /infer-categories en su lugar.
    """
    import odoo_mirror
    try:
        result = await odoo_mirror.sync_public_categories()
        return JSONResponse(content=result)
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"
        })


@app.post("/api/v1/odoo/mirror/infer-categories", tags=["Odoo"])
async def odoo_mirror_infer_categories():
    """
    Llena inferred_categories en odoo_books_mirror cruzando ISBN con las
    categorias scrapeadas de CDL (tabla books) y los XLSX de distribuidores
    (distributor_books). Prefiere books > distribuidores.
    Util cuando Odoo no tiene public_categ_ids asignados pero el scraper si.
    """
    import threading
    import sys
    import odoo_mirror

    if odoo_mirror.get_infer_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Inferencia ya esta corriendo."
        })

    def _run_in_thread():
        try:
            odoo_mirror.infer_categories_from_scraped()
        except Exception:
            pass

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={"status": "started"})


@app.get("/api/v1/odoo/mirror/infer-status", tags=["Odoo"])
async def odoo_mirror_infer_status():
    import odoo_mirror
    return JSONResponse(content=odoo_mirror.get_infer_status())


@app.post("/api/v1/odoo/categories/push", tags=["Odoo"])
async def odoo_categories_push():
    """
    Crea/encuentra en Odoo todas las product.category necesarias para
    las inferred_categories del mirror. Construye la jerarquia.
    Cachea cada path para idempotencia.
    """
    import threading
    import sys
    import odoo_mirror

    if odoo_mirror.get_push_categ_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Push de categorias ya esta corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(odoo_mirror.push_categories_to_odoo())
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={"status": "started"})


@app.post("/api/v1/odoo/categories/push-stop", tags=["Odoo"])
async def odoo_categories_push_stop():
    import odoo_mirror
    if odoo_mirror.stop_push_categories():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={"status": "error", "message": "No hay job corriendo."})


@app.get("/api/v1/odoo/categories/push-status", tags=["Odoo"])
async def odoo_categories_push_status():
    import odoo_mirror
    return JSONResponse(content=odoo_mirror.get_push_categ_status())


@app.post("/api/v1/odoo/categories/assign", tags=["Odoo"])
async def odoo_categories_assign(batch_size: int = Query(100, ge=10, le=500)):
    """
    Asigna product.template.categ_id a cada libro del mirror que tenga
    inferred_categories. Usa el cache local para resolver path -> categ_id.
    Requiere haber corrido /push antes.
    """
    import threading
    import sys
    import odoo_mirror

    if odoo_mirror.get_assign_categ_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Assign de categorias ya esta corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                odoo_mirror.assign_books_to_odoo_categories(batch_size=batch_size)
            )
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={"status": "started"})


@app.post("/api/v1/odoo/categories/assign-stop", tags=["Odoo"])
async def odoo_categories_assign_stop():
    import odoo_mirror
    if odoo_mirror.stop_assign_categories():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={"status": "error", "message": "No hay job corriendo."})


@app.get("/api/v1/odoo/categories/assign-status", tags=["Odoo"])
async def odoo_categories_assign_status():
    import odoo_mirror
    return JSONResponse(content=odoo_mirror.get_assign_categ_status())


@app.post("/api/v1/odoo/mirror/gbooks-fill", tags=["Odoo"])
async def odoo_mirror_gbooks_fill(
    concurrency: int = Query(15, ge=1, le=30),
    chunk_size: int = Query(1000, ge=100, le=5000),
):
    """
    Bulk fill desde Google Books — para cada libro del mirror sin
    gbooks_fetched_at, llama a la API y llena description, categorias
    y otros campos. Async puro, 100-1000x mas rapido que CDL.
    Tip: settea GOOGLE_BOOKS_API_KEY para subir limite a 100k req/dia.
    """
    import threading
    import sys
    import odoo_mirror

    if odoo_mirror.get_gbooks_fill_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Bulk fill ya esta corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                odoo_mirror.fill_from_google_books(
                    concurrency=concurrency, chunk_size=chunk_size,
                )
            )
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={"status": "started"})


@app.post("/api/v1/odoo/mirror/gbooks-fill-stop", tags=["Odoo"])
async def odoo_mirror_gbooks_fill_stop():
    import odoo_mirror
    if odoo_mirror.stop_gbooks_fill():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={"status": "error", "message": "No hay job corriendo."})


@app.get("/api/v1/odoo/mirror/gbooks-fill-status", tags=["Odoo"])
async def odoo_mirror_gbooks_fill_status():
    import odoo_mirror
    return JSONResponse(content=odoo_mirror.get_gbooks_fill_status())


@app.post("/api/v1/odoo/mirror/gbooks-reset-recent", tags=["Odoo"])
async def odoo_mirror_gbooks_reset_recent(
    hours_back: int = Query(24, ge=1, le=720,
                            description="Cuantas horas hacia atras buscar fetched_at sin data real"),
):
    """
    Resetea gbooks_fetched_at = NULL para libros marcados como fetched en
    las ultimas N horas que NO recibieron data real de Google Books.
    Util tras un episodio de rate limit donde se marcaron miles de
    libros como 'no match' falsamente.
    """
    import odoo_mirror
    try:
        n = odoo_mirror.reset_recent_gbooks_fetched(hours_back=hours_back)
        return JSONResponse(content={"reset": n, "hours_back": hours_back})
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"
        })


@app.post("/api/v1/odoo/mirror/cdl-fill", tags=["Odoo"])
async def odoo_mirror_cdl_fill(chunk_size: int = Query(500, ge=100, le=2000)):
    """
    Bulk scrape Casa del Libro para libros del mirror que estan en
    cdl_isbn_index. Usa proxies + Playwright (direct URL = fast).
    Guarda a books table y rellena inferred_categories + description
    en el mirror. Corre en PARALELO con gbooks-fill sin conflicto.
    """
    import threading
    import sys
    import odoo_mirror

    if odoo_mirror.get_cdl_fill_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "CDL bulk fill ya esta corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                odoo_mirror.fill_from_cdl_mirror(chunk_size=chunk_size)
            )
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={"status": "started"})


@app.post("/api/v1/odoo/mirror/cdl-fill-stop", tags=["Odoo"])
async def odoo_mirror_cdl_fill_stop():
    import odoo_mirror
    if odoo_mirror.stop_cdl_fill():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={"status": "error", "message": "No hay job corriendo."})


@app.get("/api/v1/odoo/mirror/cdl-fill-status", tags=["Odoo"])
async def odoo_mirror_cdl_fill_status():
    import odoo_mirror
    return JSONResponse(content=odoo_mirror.get_cdl_fill_status())


@app.post("/api/v1/odoo/mirror/cdl-search-fill", tags=["Odoo"])
async def odoo_mirror_cdl_search_fill(chunk_size: int = Query(200, ge=50, le=1000)):
    """
    Bulk scrape Casa del Libro buscando cada ISBN del mirror via search.
    NO requiere cdl_isbn_index — cubre TODOS los libros del mirror sin
    cdl_fetched_at. Mas lento por libro que /cdl-fill (sitemap) pero
    cubertura total. Corre en PARALELO con /cdl-fill y /gbooks-fill.
    """
    import threading
    import sys
    import odoo_mirror

    if odoo_mirror.get_cdl_search_fill_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "CDL search fill ya esta corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                odoo_mirror.fill_from_cdl_search(chunk_size=chunk_size)
            )
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={"status": "started"})


@app.post("/api/v1/odoo/mirror/cdl-search-fill-stop", tags=["Odoo"])
async def odoo_mirror_cdl_search_fill_stop():
    import odoo_mirror
    if odoo_mirror.stop_cdl_search_fill():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={"status": "error", "message": "No hay job corriendo."})


@app.get("/api/v1/odoo/mirror/cdl-search-fill-status", tags=["Odoo"])
async def odoo_mirror_cdl_search_fill_status():
    import odoo_mirror
    return JSONResponse(content=odoo_mirror.get_cdl_search_fill_status())


@app.post("/api/v1/odoo/mirror/cdl-http-fill", tags=["Odoo"])
async def odoo_mirror_cdl_http_fill(
    concurrency: int = Query(20, ge=5, le=50),
    chunk_size: int = Query(500, ge=100, le=2000),
):
    """
    Bulk scrape CDL via aiohttp+BeautifulSoup (sin browser, 60-80x mas rapido).
    Mantiene TODOS los campos: peso, alto, ancho, encuadernacion, traductor,
    ilustrador, coleccion, descripcion, categorias, autor, editorial, paginas,
    idioma, fecha, ISBN, imagen.

    Throughput tipico: ~2000 libros/min con concurrency 20.
    Auto-throttle: si CDL devuelve 429/403, se detiene tras 3 hits.
    """
    import threading
    import sys
    import odoo_mirror

    if odoo_mirror.get_cdl_http_fill_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "CDL HTTP fill ya esta corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                odoo_mirror.fill_from_cdl_http(
                    concurrency=concurrency, chunk_size=chunk_size,
                )
            )
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={"status": "started", "concurrency": concurrency})


@app.post("/api/v1/odoo/mirror/cdl-http-fill-stop", tags=["Odoo"])
async def odoo_mirror_cdl_http_fill_stop():
    import odoo_mirror
    if odoo_mirror.stop_cdl_http_fill():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={"status": "error", "message": "No hay job corriendo."})


@app.get("/api/v1/odoo/mirror/cdl-http-fill-status", tags=["Odoo"])
async def odoo_mirror_cdl_http_fill_status():
    import odoo_mirror
    return JSONResponse(content=odoo_mirror.get_cdl_http_fill_status())


# ─── REST API — AZETA Stock Sync ─────────────────────────────────────
#
# AZETA expone su stock por HTTP CSV (no por SINLI email como los otros 11
# proveedores). Este fetcher descarga el CSV y popula libros_proveedor para
# que el sync SINLI -> Odoo (otro Claude) lo recoja y lo lleve a Odoo AZE01.
# NO escribimos stock.quant en Odoo desde aqui (eso es del sync por contrato).

@app.post("/api/v1/azeta/stock-sync", tags=["AZETA"])
async def azeta_stock_sync(batch_size: int = Query(500, ge=100, le=2000)):
    """
    Descarga el CSV de stock de AZETA y popula libros_proveedor.
    Idempotente — el patron IS DISTINCT FROM solo mueve actualizado_en si
    el stock cambio realmente.
    """
    import threading
    import sys
    import azeta_stock

    if azeta_stock.get_azeta_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "AZETA sync ya esta corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                azeta_stock.run_azeta_sync(batch_size=batch_size)
            )
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={"status": "started"})


@app.post("/api/v1/azeta/stock-sync-stop", tags=["AZETA"])
async def azeta_stock_sync_stop():
    import azeta_stock
    if azeta_stock.stop_azeta_sync():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No hay job corriendo."
    })


@app.get("/api/v1/azeta/stock-status", tags=["AZETA"])
async def azeta_stock_status():
    """Estado del job + stats persistentes (cuantos libros AZETA tienen stock)."""
    import azeta_stock
    return JSONResponse(content=azeta_stock.get_azeta_status())


@app.post("/api/v1/azeta/catalog-sync", tags=["AZETA"])
async def azeta_catalog_sync(batch_size: int = Query(500, ge=100, le=2000)):
    """
    Descarga el CATALOGO completo de AZETA (~1M libros, ZIP 200MB) y carga
    al odoo_books_mirror todos los campos descriptivos: titulo, autor,
    editorial, precio EUR, peso, dimensiones, encuadernacion, categorias,
    descripcion, portada, idioma, fecha edicion.

    Solo actualiza libros que YA estan en el mirror (no crea nuevos).
    Reusa columnas cdl_* con inferred_source='azeta_catalog'.
    El precio EUR va a azeta_price_eur (no cdl_price que es text/COP).

    NO push a Odoo desde aqui — eso sera la Fase 2 cuando el mirror este
    confirmado. Tarda ~5-15 min completo.
    """
    import threading
    import sys
    import azeta_catalog

    if azeta_catalog.get_catalog_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "AZETA catalog sync ya esta corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                azeta_catalog.run_catalog_sync(batch_size=batch_size)
            )
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={"status": "started"})


@app.post("/api/v1/azeta/catalog-sync-stop", tags=["AZETA"])
async def azeta_catalog_sync_stop():
    import azeta_catalog
    if azeta_catalog.stop_catalog_sync():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No hay job corriendo."
    })


@app.get("/api/v1/azeta/feed/ficheros", tags=["AZETA"])
async def azeta_feed_ficheros():
    """Que feeds de descuento hay ahora mismo en la carpeta SFTP."""
    import azeta_feed
    try:
        return JSONResponse(content={"carpeta": azeta_feed.SFTP_DIR,
                                     "ficheros": azeta_feed.listar_ficheros()})
    except Exception as e:
        return JSONResponse(status_code=502, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})


@app.post("/api/v1/azeta/feed/cargar", tags=["AZETA"])
async def azeta_feed_cargar(
    fichero: str | None = Query(None, description="vacio = el mas reciente"),
    dry_run: bool = Query(False, description="True = leer y contar, sin guardar"),
):
    """
    Carga el feed de descuentos de AZETA desde la carpeta SFTP.

    El fichero completo son 720 MB, asi que se lee en streaming. Tarda.
    """
    import threading
    import azeta_feed

    if azeta_feed.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay una carga del feed corriendo."})

    threading.Thread(target=azeta_feed.cargar,
                     args=(fichero, dry_run), daemon=True).start()
    return JSONResponse(content={"status": "started", "fichero": fichero,
                                 "dry_run": dry_run})


@app.get("/api/v1/azeta/feed/estado", tags=["AZETA"])
async def azeta_feed_estado():
    import azeta_feed
    return JSONResponse(content=azeta_feed.get_status())


@app.post("/api/v1/azeta/feed/parar", tags=["AZETA"])
async def azeta_feed_parar():
    import azeta_feed
    if azeta_feed.stop():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No hay carga corriendo."})


@app.post("/api/v1/azeta/feed/cron/start", tags=["AZETA"])
async def azeta_feed_cron_start():
    import azeta_feed
    if azeta_feed.start_cron():
        return JSONResponse(content={"status": "started",
                                     "interval_s": azeta_feed.CRON_INTERVAL_S})
    return JSONResponse(status_code=400, content={
        "status": "error",
        "message": "Ya estaba corriendo, o falta AZETA_SFTP_PASS."})


@app.post("/api/v1/azeta/feed/cron/stop", tags=["AZETA"])
async def azeta_feed_cron_stop():
    import azeta_feed
    if azeta_feed.stop_cron():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No estaba corriendo."})


@app.get("/api/v1/azeta/feed/cron/status", tags=["AZETA"])
async def azeta_feed_cron_status():
    import azeta_feed
    return JSONResponse(content=azeta_feed.get_cron_status())


@app.get("/api/v1/panel/disponibilidad", tags=["Informes"])
async def panel_disponibilidad_resumen(
    forzar: bool = Query(False, description="saltarse la cache de 60 s"),
):
    """
    Todo lo que pinta la pestaña de Disponibilidad, en una sola llamada.

    Va a un hilo: recorre las ~650.000 filas de libros_proveedor y eso no se
    espera desde el bucle del servidor.
    """
    import asyncio as _a
    import panel_disponibilidad
    try:
        return JSONResponse(content=await _a.to_thread(
            panel_disponibilidad.resumen, forzar))
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})


@app.get("/api/v1/informes/precios-ejemplos", tags=["Informes"])
async def informe_precios_ejemplos(
    por_caso: int = Query(15, ge=1, le=200,
                          description="filas de cada caso y proveedor"),
):
    """
    Unas pocas filas por proveedor de cada caso -- nos manda CON IVA o SIN
    IVA -- para que cada uno pueda comprobarlo contra su propio fichero.
    """
    import asyncio as _a
    import informe_precios
    if informe_precios.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay un informe generandose."})
    res = await _a.to_thread(informe_precios.ejemplos, por_caso, None)
    if res.get("status") != "completed":
        return JSONResponse(status_code=500, content=res)
    return FileResponse(
        res["ruta"],
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=os.path.basename(res["ruta"]))


@app.get("/api/v1/informes/precios-catalogo", tags=["Informes"])
async def informe_precios_catalogo():
    """
    Una fila por ISBN con el PVP de CADA proveedor en su columna, el PVP de
    referencia, lo que cobramos hoy y la diferencia. Es el fichero para
    evaluar el impacto economico.

    Tarda varios minutos: cruza libros_proveedor con el feed de AZETA y con
    catalogo_publicable.
    """
    import asyncio as _a
    import informe_precios
    if informe_precios.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay un informe generandose."})
    res = await _a.to_thread(informe_precios.catalogo)
    if res.get("status") != "completed":
        return JSONResponse(status_code=500, content=res)
    return FileResponse(
        res["ruta"],
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=os.path.basename(res["ruta"]),
        headers={"X-Isbns": str(res["isbns"]),
                 "X-Afectados": str(res["afectados"]),
                 "X-Impacto-Eur": str(res["impacto_eur"])})


@app.get("/api/v1/informes/precios/estado", tags=["Informes"])
async def informe_precios_estado():
    import informe_precios
    return JSONResponse(content=informe_precios.get_status())


@app.get("/api/v1/precios/referencia/proveedores", tags=["Precios"])
async def precios_ref_proveedores():
    """Que manda cada proveedor: el PVP o la base imponible. Solo mide."""
    import asyncio as _a
    import precios_referencia as pr
    return JSONResponse(content=await _a.to_thread(
        pr.clasificar_proveedores, False))


@app.post("/api/v1/precios/referencia/fijar-modo", tags=["Precios"])
async def precios_ref_fijar_modo(
    proveedor_email: str = Query(..., description="buzon del proveedor"),
    modo: str = Query(..., description="pvp | base | desconocido"),
):
    """
    Clavar a mano lo que manda un proveedor; gana sobre lo medido.

    Para PODIPRINT y para cualquiera que nos lo confirme por escrito: su
    respuesta vale mas que nuestra estadistica.
    """
    import asyncio as _a
    import precios_referencia as pr
    try:
        return JSONResponse(content=await _a.to_thread(
            pr.fijar_modo, proveedor_email, modo))
    except ValueError as e:
        return JSONResponse(status_code=400,
                            content={"status": "error", "message": str(e)})


@app.post("/api/v1/precios/referencia/construir", tags=["Precios"])
async def precios_ref_construir(
    dry_run: bool = Query(True, description="en seco no escribe nada"),
):
    """
    Calcula el PVP de referencia de cada ISBN: AZETA cuando lo tiene, y si
    no, el precio del proveedor corregido con su IVA.

    Tarda varios minutos. En seco la primera vez, siempre.
    """
    import asyncio as _a
    import precios_referencia as pr
    if pr.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay un calculo en marcha."})
    return JSONResponse(content=await _a.to_thread(pr.construir, dry_run))


@app.get("/api/v1/precios/referencia/estado", tags=["Precios"])
async def precios_ref_estado():
    import precios_referencia as pr
    return JSONResponse(content=pr.get_status())


@app.get("/api/v1/precios/referencia/impacto", tags=["Precios"])
async def precios_ref_impacto(
    limite: int = Query(40, ge=1, le=500, description="filas de muestra"),
    capa0: bool = Query(False, description="partir del PVP ajustado al margen"),
):
    """Cuanto subiria cada precio si se aplicase la referencia. No escribe."""
    import asyncio as _a
    import precios_referencia as pr
    return JSONResponse(content=await _a.to_thread(pr.impacto, limite, capa0))


@app.post("/api/v1/shopify/precios/leer", tags=["Shopify"])
async def shopify_precios_leer():
    """Baja de la tienda el precio actual de cada libro. Solo lee."""
    import asyncio as _a
    import shopify_precios as sp
    return JSONResponse(content=await _a.to_thread(sp.exportar_precios))


@app.get("/api/v1/shopify/precios/comparar", tags=["Shopify"])
async def shopify_precios_comparar(
    limite_muestra: int = Query(40, ge=1, le=500),
):
    """
    Que precios cambiarian y cuantos bajarian. No escribe nada.

    Las que bajan son la señal de alarma: hay que mirarlas antes de
    aplicar nada.
    """
    import asyncio as _a
    import shopify_precios as sp
    return JSONResponse(content=await _a.to_thread(sp.comparar, limite_muestra))


@app.post("/api/v1/shopify/precios/sincronizar", tags=["Shopify"])
async def shopify_precios_sincronizar(
    dry_run: bool = Query(True, description="en seco no escribe en la tienda"),
    solo_subidas: bool = Query(True, description="no bajar precios solo"),
    limite: int | None = Query(None, ge=1, description="tope de libros"),
):
    """Escribe en Shopify los precios que han cambiado."""
    import asyncio as _a
    import shopify_precios as sp
    if sp.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay una sincronizacion en marcha."})
    return JSONResponse(content=await _a.to_thread(
        sp.sincronizar, dry_run, solo_subidas, limite))


@app.get("/api/v1/shopify/precios/estado", tags=["Shopify"])
async def shopify_precios_estado():
    import shopify_precios as sp
    return JSONResponse(content={"job": sp.get_status(),
                                 "cron": sp.get_cron_status()})


@app.post("/api/v1/shopify/precios/parar", tags=["Shopify"])
async def shopify_precios_parar():
    import shopify_precios as sp
    return JSONResponse(content={"status": "ok", "parado": sp.stop()})


@app.get("/api/v1/precios/referencia/cambios-odoo", tags=["Precios"])
async def precios_ref_cambios_odoo():
    """
    Excel con lo que cambiaria de precio en Odoo, fila a fila.

    Incluye a proposito los que se quedan fuera -los que bajarian y los que
    se archivarian- diciendo por que: son los unicos que hay que mirar a
    mano. No escribe nada en Odoo.
    """
    import asyncio as _a
    import precios_referencia as pr
    if pr.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay un trabajo en marcha."})
    res = await _a.to_thread(pr.cambios_odoo)
    if res.get("status") != "completed":
        return JSONResponse(status_code=500, content=res)
    return FileResponse(
        res["ruta"],
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=os.path.basename(res["ruta"]),
        headers={"X-Suben": str(res["suben"]),
                 "X-Bajan": str(res["bajan"]),
                 "X-Euros": str(res["euros_que_suben"])})


@app.get("/api/v1/admin/odoo-movimientos", tags=["Admin"])
async def admin_odoo_movimientos(
    isbn: str = Query(..., description="ISBN/EAN del libro"),
    limite: int = Query(100, ge=1, le=500),
):
    """
    El libro mayor de almacen de un ISBN: cada entrada y cada salida.

    Es lo que en Odoo esta en Inventario - Informes - Movimientos de
    producto, pero sin tener que navegar hasta alli.

    Importante para leerlo: trabajamos en dropship, asi que NO hay
    recepciones de proveedor. El stock entra por "Ajuste de inventario"
    -el eco del fichero que manda el proveedor- y sale a "Clientes" cuando
    se vende. Un libro sin movimientos de entrada no es un fallo: es que
    su stock se escribio por ajuste y, al llegar a cero, Odoo borro el
    registro.
    """
    from odoo_client import OdooClient
    isbn = (isbn or "").strip()
    out: dict = {"isbn": isbn}
    try:
        async with OdooClient() as odoo:
            prods = await odoo.search_read(
                "product.product", [["barcode", "=", isbn]],
                ["id", "name"], limit=5)
            if not prods:
                return JSONResponse(status_code=404, content={
                    "isbn": isbn, "error": "no existe en Odoo"})
            out["productos"] = [{"id": p["id"], "name": p.get("name")}
                                for p in prods]
            ids = [p["id"] for p in prods]
            lineas = await odoo.search_read(
                "stock.move.line",
                [["product_id", "in", ids]],
                ["date", "quantity", "location_id", "location_dest_id",
                 "reference", "state", "picking_id"],
                limit=limite, order="date desc")

            def _n(v):
                return v[1] if isinstance(v, list) and len(v) > 1 else v

            out["movimientos"] = [{
                "fecha": m.get("date"),
                "cantidad": m.get("quantity"),
                "desde": _n(m.get("location_id")),
                "hacia": _n(m.get("location_dest_id")),
                "referencia": m.get("reference"),
                "albaran": _n(m.get("picking_id")) or None,
                "estado": m.get("state"),
            } for m in lineas]
            out["total"] = len(out["movimientos"])
            entradas = sum(float(m["cantidad"] or 0) for m in out["movimientos"]
                           if "Stock" in str(m["hacia"] or ""))
            salidas = sum(float(m["cantidad"] or 0) for m in out["movimientos"]
                          if "Stock" in str(m["desde"] or ""))
            out["resumen"] = {"entradas_a_almacen": entradas,
                              "salidas_de_almacen": salidas}
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "isbn": isbn, "error": f"{type(e).__name__}: {e}"[:200]})
    return JSONResponse(content=out)


@app.get("/api/v1/informes/metadata", tags=["Informes"])
async def informe_metadata(
    todos: bool = Query(False, description="True = los 1,3 millones del "
                                           "espejo; False = solo los que "
                                           "tienen ficha"),
):
    """
    Excel con la ficha de cada libro: autor, editorial, coleccion, idioma,
    paginas, encuadernacion y —lo que nadie tenia junto— PESO, ALTO y ANCHO.

    Las medidas solo existen en el scrapeo de Casa del Libro y llegan como
    texto con unidad; aqui salen ya como numero para poder filtrarlas.
    """
    import asyncio as _a
    import informe_metadata as im
    if im.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay un informe generandose."})
    res = await _a.to_thread(im.generar, todos)
    if res.get("status") != "completed":
        return JSONResponse(status_code=500, content=res)
    return FileResponse(
        res["ruta"],
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=os.path.basename(res["ruta"]),
        headers={"X-Filas": str(res["filas"]),
                 "X-Con-Peso": str(res["con_peso"]),
                 "X-Con-Medidas": str(res["con_medidas"])})


@app.get("/api/v1/informes/stock-excel", tags=["Informes"])
async def informe_stock_excel():
    """
    Excel con todos los libros con stock y quien puede servirlos.

    Dos hojas con los mismos libros y las mismas columnas —una por
    proveedor—: "Disponibilidad" con SI/NO y "Unidades" con cuantas hay.
    Es la foto del momento en que se pide.

    Tarda unos minutos: son ~550.000 ISBN. Va a un hilo y NO se espera desde
    el bucle del servidor, que es lo que tumbo el panel el 13/10.
    """
    import asyncio as _a
    import informe_stock

    if informe_stock.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay un informe generandose."})

    res = await _a.to_thread(informe_stock.generar)
    if res.get("status") != "completed":
        return JSONResponse(status_code=500, content=res)

    return FileResponse(
        res["ruta"],
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=os.path.basename(res["ruta"]),
        headers={
            "X-Informe-Isbns": str(res["isbns"]),
            "X-Informe-Generado": res["generado_en"],
            "X-Informe-Max-Proveedores": str(res["max_proveedores"]),
        })


@app.get("/api/v1/informes/stock-excel/estado", tags=["Informes"])
async def informe_stock_excel_estado():
    import informe_stock
    return JSONResponse(content=informe_stock.get_status())


@app.get("/api/v1/precios/impacto-descuentos", tags=["Precios"])
async def precios_impacto_descuentos(
    margen: float | None = Query(None, ge=0, lt=100,
                                 description="margen objetivo en %; vacio = el configurado"),
):
    """
    Cuanto subiria el PVP si se aplicara la Capa 0, y a cuantos libros.

    NO cambia nada: es el informe previo. Cruza el feed de descuentos de
    AZETA con lo que hoy vendemos de AZETA, para que el numero sea el de
    libros reales y no el del catalogo entero del proveedor.
    """
    import db as dbmod
    import pricing_engine as pe
    import azeta_feed

    m = pe.MARGEN_OBJETIVO if margen is None else float(margen)
    conn = dbmod.get_connection()
    cur = conn.cursor()
    try:
        dbmod.execute_query(cur, f"""
            SELECT f.descuento, COUNT(*), SUM(f.pvp), AVG(f.pvp)
            FROM {azeta_feed.TABLA} f
            JOIN libros_proveedor lp
              ON lp.isbn = f.isbn
             AND lp.proveedor_email = 'info@azetadistribuciones.es'
             AND lp.stock_disponible > 0
            WHERE f.activo AND f.descuento IS NOT NULL AND f.pvp > 0
            GROUP BY f.descuento
            ORDER BY f.descuento DESC
        """)
        tramos, afectados, total = [], 0, 0
        pvp_antes = pvp_despues = 0.0
        for desc, n, suma, media in cur.fetchall():
            d = float(desc); n = int(n); suma = float(suma or 0)
            factor = 1.0 if d >= m else (1 - d / 100) / (1 - m / 100)
            total += n
            pvp_antes += suma
            pvp_despues += suma * factor
            if d < m:
                afectados += n
            tramos.append({
                "descuento_pct": d, "libros": n,
                "pvp_medio": round(float(media or 0), 2),
                "factor": round(factor, 4),
                "subida_pct": round((factor - 1) * 100, 1),
                "cumple_ya": d >= m,
            })
        return JSONResponse(content={
            "margen_objetivo_pct": m,
            "variable": "KALAMO_MARGEN_OBJETIVO_PCT",
            "libros_de_azeta_con_stock_y_descuento": total,
            "a_los_que_subiria_el_pvp": afectados,
            "ya_cumplen": total - afectados,
            "suma_pvp_actual": round(pvp_antes, 2),
            "suma_pvp_ajustado": round(pvp_despues, 2),
            "subida_media_pct": (round((pvp_despues / pvp_antes - 1) * 100, 2)
                                 if pvp_antes else None),
            "tramos": tramos,
            "aviso": "Informe previo. No se ha cambiado ningun precio.",
        })
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})
    finally:
        try:
            conn.close()
        except Exception:
            pass


@app.post("/api/v1/azeta/catalog-cron/start", tags=["AZETA"])
async def azeta_catalog_cron_start():
    """Arranca el reloj diario del catalogo de AZETA."""
    import azeta_catalog
    if azeta_catalog.start_cron():
        return JSONResponse(content={
            "status": "started",
            "interval_s": azeta_catalog.CRON_INTERVAL_S})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "Ya estaba corriendo."})


@app.post("/api/v1/azeta/catalog-cron/stop", tags=["AZETA"])
async def azeta_catalog_cron_stop():
    import azeta_catalog
    if azeta_catalog.stop_cron():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No estaba corriendo."})


@app.get("/api/v1/azeta/catalog-cron/status", tags=["AZETA"])
async def azeta_catalog_cron_status():
    import azeta_catalog
    return JSONResponse(content=azeta_catalog.get_cron_status())


@app.get("/api/v1/azeta/catalog-status", tags=["AZETA"])
async def azeta_catalog_status():
    import azeta_catalog
    return JSONResponse(content=azeta_catalog.get_catalog_status())


# ─── Fase 2: push de datos AZETA del mirror a Odoo ─────────────────

@app.post("/api/v1/azeta/push-to-odoo", tags=["AZETA"])
async def azeta_push_to_odoo(
    test_isbn: str | None = Query(None, description="ISBN único para validar (modo test)"),
    max_books: int | None = Query(None, ge=1, description="Tope de libros (None = todos)"),
    batch_size: int = Query(200, ge=10, le=1000),
):
    """
    Fase 2 AZETA. Lee odoo_books_mirror WHERE azeta_fetched_at IS NOT NULL
    y escribe en Odoo:
      - product.template: description, weight (kg), list_price (EUR)
      - product.template.categ_id (desde cache de odoo_product_categories_cache)
      - stock.quant en AZE01 (location 14, cap 50, stock=0 NO borra)

    test_isbn: procesa solo ese ISBN — útil para validar con 1 libro antes
    de soltar 1M. max_books: tope total. Sin args = push completo de todos
    los libros AZETA enriquecidos.

    Requiere: cache de categorías (push_categories_to_odoo + assign) corrido.
    """
    import threading
    import sys
    import azeta_push_odoo

    if azeta_push_odoo.get_push_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "AZETA push ya esta corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                azeta_push_odoo.run_azeta_push(
                    batch_size=batch_size,
                    test_isbn=test_isbn,
                    max_books=max_books,
                )
            )
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={"status": "started", "test_isbn": test_isbn,
                                  "max_books": max_books})


@app.post("/api/v1/azeta/push-to-odoo-stop", tags=["AZETA"])
async def azeta_push_to_odoo_stop():
    import azeta_push_odoo
    if azeta_push_odoo.stop_push():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No hay job corriendo."
    })


@app.get("/api/v1/azeta/push-to-odoo-status", tags=["AZETA"])
async def azeta_push_to_odoo_status():
    import azeta_push_odoo
    return JSONResponse(content=azeta_push_odoo.get_push_status())


# ─── AZETA STOCK-ONLY PUSH + CRON ────────────────────────────────────

@app.post("/api/v1/azeta/stock-push-only", tags=["AZETA"])
async def azeta_stock_push_only(
    test_isbn: str | None = Query(None, description="ISBN único (modo test)"),
    max_books: int | None = Query(None, ge=1, description="Tope de libros"),
    concurrency: int | None = Query(None, ge=1, le=32, description="workers en paralelo"),
):
    """
    Push SOLO de stock.quant en AZE01. No toca description/weight/categ.
    Mucho más rápido que push-to-odoo completo.

    concurrency: workers en paralelo (default env AZETA_PUSH_CONCURRENCY o 8).

    Usa libros_proveedor AZETA como fuente de qty (debes haber corrido
    /api/v1/azeta/stock-sync antes para tenerlo fresco).
    """
    import threading
    import sys
    import azeta_push_odoo

    if azeta_push_odoo.get_stock_push_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "AZETA stock push ya esta corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                azeta_push_odoo.run_azeta_stock_push_only(
                    test_isbn=test_isbn, max_books=max_books,
                    concurrency=concurrency,
                )
            )
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={"status": "started", "test_isbn": test_isbn,
                                  "max_books": max_books,
                                  "concurrency": concurrency})


@app.post("/api/v1/azeta/stock-push-only-stop", tags=["AZETA"])
async def azeta_stock_push_only_stop():
    import azeta_push_odoo
    if azeta_push_odoo.stop_stock_push():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No hay job corriendo."
    })


@app.get("/api/v1/azeta/stock-push-only-status", tags=["AZETA"])
async def azeta_stock_push_only_status():
    import azeta_push_odoo
    return JSONResponse(content=azeta_push_odoo.get_stock_push_status())


@app.post("/api/v1/azeta/stock-cycle", tags=["AZETA"])
async def azeta_stock_cycle():
    """
    Ciclo completo AZETA en UNA llamada: fetcher CSV -> libros_proveedor
    -> push incremental a Odoo AZE01 (solo libros cuyo stock cambio desde
    el ultimo ciclo, via marker) -> avanza marker.

    Pensado para schedulers externos (n8n cada 1h). Idempotente. Si ya
    hay un ciclo corriendo devuelve 409. El resultado queda en event_log
    (tab Auditoria) y en /api/v1/azeta/stock-push-only-status.
    """
    import threading
    import sys
    import azeta_push_odoo
    import azeta_stock

    if (azeta_push_odoo.get_stock_push_status().get("status") == "running"
            or azeta_stock.get_azeta_status().get("status") == "running"):
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ciclo AZETA ya esta corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(azeta_push_odoo.run_full_stock_cycle())
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={"status": "started", "mode": "full_cycle"})


@app.post("/api/v1/auto-scrape/run", tags=["Auto-Scrape"])
async def auto_scrape_run(
    max_new: int | None = Query(None, ge=1, description="Tope de nuevos (test)"),
    test_sample: int | None = Query(None, ge=1, le=5000,
        description="Modo prueba: reporte de N ya creados + webhook, sin crear/scrapear"),
):
    """
    Ciclo autonomo de libros nuevos: detecta ISBNs con stock que no estan en
    Odoo -> enriquece via CDL -> crea + etiqueta -> genera reporte Excel ->
    avisa a Server A por webhook (ellos envian el correo). 1x/dia via n8n.
    409 si ya hay uno corriendo.
    """
    import threading
    import sys
    import auto_scrape

    if auto_scrape.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Auto-scrape ya esta corriendo."})

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(auto_scrape.run_auto_scrape_cycle(
                max_new=max_new, test_sample=test_sample))
        finally:
            loop.close()

    threading.Thread(target=_run_in_thread, daemon=True).start()
    return JSONResponse(content={"status": "started", "max_new": max_new,
                                 "test_sample": test_sample})


@app.get("/api/v1/auto-scrape/status", tags=["Auto-Scrape"])
async def auto_scrape_status():
    import auto_scrape
    return JSONResponse(content=auto_scrape.get_status())


@app.post("/api/v1/auto-scrape/cron/start", tags=["Auto-Scrape"])
async def auto_scrape_cron_start():
    """
    Activa el ciclo diario de libros nuevos (detectar -> scrapear CDL ->
    crear en Odoo -> Excel -> webhook a Server A para el correo).
    Para auto-arrancar tras reboot: AUTO_SCRAPE_CRON_ENABLED=1.
    """
    import auto_scrape
    if auto_scrape.start_cron():
        return JSONResponse(content={"status": "started",
                                      "interval_s": auto_scrape.CRON_INTERVAL_S})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "Cron ya corriendo o sin event loop."})


@app.post("/api/v1/auto-scrape/cron/stop", tags=["Auto-Scrape"])
async def auto_scrape_cron_stop():
    import auto_scrape
    if auto_scrape.stop_cron():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "Cron no estaba corriendo."})


@app.get("/api/v1/auto-scrape/cron/status", tags=["Auto-Scrape"])
async def auto_scrape_cron_status():
    import auto_scrape
    return JSONResponse(content=auto_scrape.get_cron_status())


@app.get("/api/v1/reportes/{report_id}", tags=["Auto-Scrape"])
async def get_reporte(report_id: str):
    """Sirve el Excel de un reporte de auto-scrape. Protegido por el Basic
    Auth global (Server A lo descarga con las credenciales de la API)."""
    import re
    import auto_scrape
    if not re.fullmatch(r"[A-Za-z0-9_-]+", report_id):
        return JSONResponse(status_code=400, content={"error": "id invalido"})
    path = os.path.join(auto_scrape.REPORTS_DIR, f"{report_id}.xlsx")
    if not os.path.isfile(path):
        return JSONResponse(status_code=404, content={"error": "reporte no encontrado"})
    return FileResponse(
        path, filename=f"{report_id}.xlsx",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.get("/api/v1/manual/dates", tags=["Relleno Manual"])
async def manual_dates(tipo: str = Query("no_scrapeados")):
    import manual_fill
    if tipo not in ("no_scrapeados", "todos"):
        return JSONResponse(status_code=400, content={"error": "tipo invalido"})
    return JSONResponse(content={"tipo": tipo, "fechas": manual_fill.get_dates(tipo)})


@app.get("/api/v1/manual/pending", tags=["Relleno Manual"])
async def manual_pending(
    tipo: str = Query("no_scrapeados"),
    fecha: str = Query(...),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    import manual_fill
    if tipo not in ("no_scrapeados", "todos"):
        return JSONResponse(status_code=400, content={"error": "tipo invalido"})
    return JSONResponse(content=manual_fill.get_pending(tipo, fecha, page, page_size))


@app.post("/api/v1/manual/save", tags=["Relleno Manual"])
async def manual_save(request: Request):
    import manual_fill
    data = await request.json()
    if not data.get("isbn"):
        return JSONResponse(status_code=400, content={"error": "isbn requerido"})
    try:
        res = await manual_fill.save_book(data)
        return JSONResponse(content=res)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": f"{type(e).__name__}: {str(e)[:200]}"})


@app.post("/api/v1/pricing/mass-update", tags=["Precios"])
async def pricing_mass_update(
    dry_run: bool = Query(True, description="True = solo calcular, sin escribir"),
    limit: int | None = Query(None, ge=1, description="Tope (test)"),
    solo_suplemento: bool = Query(
        False, description="Solo los tramos 2,90-7,50 donde la Capa 1 suma. "
                           "Recomendado: la corrida completa baja precios"),
    solo_subidas: bool = Query(
        False, description="No tocar los que bajarian de precio: son los que "
                           "tienen el pvp_base sin relacion con su precio"),
    desde_referencia: bool = Query(
        False, description="Tomar el PVP de pvp_referencia -AZETA, o el "
                           "precio del proveedor corregido con su IVA- en "
                           "vez de pvp_base, que es el scrapeo del dia del "
                           "alta. Es la misma fuente que usan los "
                           "marketplaces: pone a Odoo a decir lo mismo"),
    apagar_sin_precio: bool = Query(
        True, description="Archivar (active=False) los que se queden por "
                          "debajo de 2,90. OJO: solo_subidas NO frena esto, "
                          "va por rama aparte. Ponerlo en false para tocar "
                          "precios sin sacar nada de la tienda"),
):
    """
    Motor de precios (API-15, Capa 1): aplica el suplemento por PVP bajo
    sobre pvp_base y apaga (active=False) los < 2,90 y sin precio.
    Idempotente. dry_run=True por defecto. 409 si ya corre.

    MIRAR "bajarian" ANTES DE APLICAR. La corrida completa reescribe
    list_price = pvp_base para todo, asi que se lleva por delante cualquier
    precio que hoy este por encima del PVP: el 08/09/2026 habria bajado
    89.936 libros con stock vendible, uno de 172,00 EUR a 38,46. Para
    corregir solo la Capa 1 que falta, usar solo_suplemento=true.
    """
    import threading
    import sys
    import pricing_engine

    if pricing_engine.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Actualizacion de precios ya corriendo."})

    def _run():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        loop = asyncio.new_event_loop(); asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(pricing_engine.run_price_update(
                dry_run=dry_run, limit=limit,
                solo_suplemento=solo_suplemento,
                solo_subidas=solo_subidas,
                desde_referencia=desde_referencia,
                apagar_sin_precio=apagar_sin_precio))
        finally:
            loop.close()

    threading.Thread(target=_run, daemon=True).start()
    return JSONResponse(content={"status": "started", "dry_run": dry_run,
                                 "desde_referencia": desde_referencia})


@app.get("/api/v1/pricing/cron/status", tags=["Precios"])
async def pricing_cron_status():
    import pricing_engine
    return JSONResponse(content=pricing_engine.get_cron_status())


@app.post("/api/v1/pricing/cron/stop", tags=["Precios"])
async def pricing_cron_stop():
    import pricing_engine
    return JSONResponse(content={"status": "ok",
                                 "parado": pricing_engine.stop_cron()})


@app.get("/api/v1/pricing/status", tags=["Precios"])
async def pricing_status():
    import pricing_engine
    return JSONResponse(content=pricing_engine.get_status())


@app.post("/api/v1/azeta/absence-shutdown", tags=["AZETA"])
async def azeta_absence_shutdown(
    dry_run: bool = Query(True, description="True = solo calcular, sin escribir"),
):
    """
    Apagado por ausencia AZETA: libros con stock en AZE01 que NO vinieron
    en el ultimo CSV de stock -> stock 0. Guardas: frescura <6h,
    completitud >=250k presentes (CSV truncado aborta), tope 15% apagado.
    SIEMPRE dry_run primero.
    """
    import threading
    import sys
    import azeta_push_odoo

    if azeta_push_odoo.get_absence_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Apagado AZETA ya esta corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                azeta_push_odoo.run_azeta_absence_shutdown(dry_run=dry_run))
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={"status": "started", "dry_run": dry_run})


@app.get("/api/v1/azeta/absence-status", tags=["AZETA"])
async def azeta_absence_status():
    import azeta_push_odoo
    return JSONResponse(content=azeta_push_odoo.get_absence_status())


@app.post("/api/v1/azeta/stock-cron/start", tags=["AZETA"])
async def azeta_stock_cron_start():
    """
    Arranca el cron interno: cada 1h descarga CSV de stock AZETA al
    mirror y luego pushea stock.quant a Odoo AZE01.

    Idempotente. El estado vive en memoria — si reinicias el servidor el
    cron NO se reinicia salvo que AZETA_STOCK_CRON_ENABLED=1 en env.
    """
    import azeta_push_odoo
    if azeta_push_odoo.start_stock_cron():
        return JSONResponse(content={
            "status": "started",
            "interval_s": azeta_push_odoo.CRON_INTERVAL_S,
        })
    return JSONResponse(status_code=400, content={
        "status": "error",
        "message": "Cron ya estaba corriendo o no hay event loop."
    })


@app.post("/api/v1/azeta/stock-cron/stop", tags=["AZETA"])
async def azeta_stock_cron_stop():
    import azeta_push_odoo
    if azeta_push_odoo.stop_stock_cron():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "Cron no estaba corriendo."
    })


@app.get("/api/v1/azeta/stock-cron/status", tags=["AZETA"])
async def azeta_stock_cron_status():
    import azeta_push_odoo
    return JSONResponse(content=azeta_push_odoo.get_cron_status())


@app.post("/api/v1/azeta/stock-marker-to-now", tags=["AZETA"])
async def azeta_stock_marker_to_now():
    """
    Setea el marker stock_actualizado_en a NOW(). Hacer DESPUES del push
    inicial completo para que el cron solo procese cambios futuros.
    """
    import azeta_push_odoo
    azeta_push_odoo._set_azeta_marker_to_now()
    marker = azeta_push_odoo._get_azeta_marker()
    return JSONResponse(content={"status": "ok", "marker": str(marker)})


# ─── Odoo Tags: clasificación Completo/Web/Foto/Stock/Bloqueado ──────

@app.post("/api/v1/odoo/tags/classify", tags=["Odoo Tags"])
async def odoo_tags_classify(
    dry_run: bool = Query(False, description="Si True, no escribe en Odoo"),
):
    """
    Clasifica los libros del mirror y asigna tags en Odoo:
    Completo / Web / Foto / Stock. Respeta Bloqueado si esta puesto.
    """
    import threading
    import sys
    import odoo_tags

    if odoo_tags.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Tag job ya esta corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                odoo_tags.run_tag_classification(dry_run=dry_run)
            )
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={"status": "started", "dry_run": dry_run})


@app.post("/api/v1/odoo/tags/classify-stop", tags=["Odoo Tags"])
async def odoo_tags_classify_stop():
    import odoo_tags
    if odoo_tags.stop():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No hay job corriendo."
    })


@app.get("/api/v1/odoo/tags/classify-status", tags=["Odoo Tags"])
async def odoo_tags_classify_status():
    import odoo_tags
    return JSONResponse(content=odoo_tags.get_status())


@app.get("/api/v1/odoo/tags/list", tags=["Odoo Tags"])
async def odoo_tags_list():
    """Lista todos los tags + conteo de libros por tag."""
    from odoo_client import OdooClient
    async with OdooClient() as odoo:
        tags = await odoo.search_read("product.tag", [],
            ["id", "name", "color"], order="id")
        out = []
        for t in tags:
            n = await odoo.search_count("product.template",
                [["product_tag_ids", "in", [t["id"]]]])
            out.append({"id": t["id"], "name": t["name"],
                        "color": t.get("color"), "books_count": n})
    return JSONResponse(content={"tags": out})


@app.get("/api/v1/azeta/stock-marker", tags=["AZETA"])
async def azeta_stock_marker():
    """Devuelve el marker actual + cuántos libros pendientes desde ese marker."""
    import azeta_push_odoo
    import db as dbmod
    azeta_push_odoo._ensure_azeta_marker_row()
    marker = azeta_push_odoo._get_azeta_marker()

    conn = dbmod.get_connection()
    cur = conn.cursor()
    try:
        if marker:
            dbmod.execute_query(cur, """
                SELECT COUNT(*) FROM libros_proveedor lp
                JOIN odoo_books_mirror m ON m.barcode = lp.isbn
                WHERE lp.proveedor_email = ?
                  AND m.odoo_id IS NOT NULL
                  AND lp.stock_actualizado_en > ?
            """, (azeta_push_odoo.AZETA_PROVEEDOR_EMAIL, marker))
        else:
            dbmod.execute_query(cur, """
                SELECT COUNT(*) FROM libros_proveedor lp
                JOIN odoo_books_mirror m ON m.barcode = lp.isbn
                WHERE lp.proveedor_email = ?
                  AND m.odoo_id IS NOT NULL
            """, (azeta_push_odoo.AZETA_PROVEEDOR_EMAIL,))
        pending = int(cur.fetchone()[0])
    finally:
        conn.close()

    return JSONResponse(content={
        "marker": str(marker) if marker else None,
        "pendientes_desde_marker": pending,
    })


# ─── SYNC STOCK SINLI → Odoo (proveedores no-AZETA) ──────────────────

@app.post("/api/v1/sync-stock/run-once", tags=["SINLI Sync"])
async def sync_stock_run_once(
    solo_proveedor: str | None = Query(None, description="email del proveedor (filtro, opcional)"),
    max_books: int | None = Query(None, ge=1, description="tope total (None = sin tope)"),
    concurrency: int | None = Query(None, ge=1, le=32, description="workers en paralelo"),
):
    """
    Una pasada del sync: 1 lote de hasta 2000 libros SINLI (no-AZETA) que
    hayan cambiado desde el ultimo_timestamp.

    Si pasas solo_proveedor o max_books, NO avanza el marcapaginas (modo
    validación). Para procesar normalmente y avanzar marker, no pases filtros.
    """
    import threading
    import sys
    import sync_stock_sinli

    if sync_stock_sinli.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Sync SINLI ya esta corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                sync_stock_sinli.run_once(
                    loop_until_empty=False,
                    solo_proveedor=solo_proveedor,
                    max_books=max_books,
                    concurrency=concurrency,
                )
            )
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={
        "status": "started",
        "solo_proveedor": solo_proveedor,
        "max_books": max_books,
        "concurrency": concurrency,
    })


@app.post("/api/v1/sync-stock/run-backlog", tags=["SINLI Sync"])
async def sync_stock_run_backlog(
    solo_proveedor: str | None = Query(None, description="filtro por proveedor"),
    max_books: int | None = Query(None, ge=1, description="tope total"),
    concurrency: int | None = Query(None, ge=1, le=32),
):
    """
    Modo backlog: bucle hasta vaciar todos los pendientes (~104k libros la
    primera vez). Idempotente, se puede detener con /stop.

    Si pasas solo_proveedor o max_books, NO avanza marcapaginas (validación).
    """
    import threading
    import sys
    import sync_stock_sinli

    if sync_stock_sinli.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Sync SINLI ya esta corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                sync_stock_sinli.run_once(
                    loop_until_empty=True,
                    solo_proveedor=solo_proveedor,
                    max_books=max_books,
                    concurrency=concurrency,
                )
            )
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={
        "status": "started", "mode": "backlog",
        "solo_proveedor": solo_proveedor,
        "max_books": max_books,
        "concurrency": concurrency,
    })


@app.post("/api/v1/sync-stock/stop", tags=["SINLI Sync"])
async def sync_stock_stop():
    import sync_stock_sinli
    if sync_stock_sinli.stop():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No hay sync corriendo."
    })


@app.get("/api/v1/sync-stock/status", tags=["SINLI Sync"])
async def sync_stock_status():
    import sync_stock_sinli
    return JSONResponse(content={
        "job": sync_stock_sinli.get_status(),
        "marker": sync_stock_sinli.get_marker_info(),
        "pending_count": sync_stock_sinli.get_pending_count(),
        "recent_errors": sync_stock_sinli.get_recent_errors(20),
    })


@app.post("/api/v1/sync-stock/cron/start", tags=["SINLI Sync"])
async def sync_stock_cron_start():
    """Activa cron 1h del sync SINLI."""
    import sync_stock_sinli
    if sync_stock_sinli.start_cron():
        return JSONResponse(content={
            "status": "started",
            "interval_s": sync_stock_sinli.CRON_INTERVAL_S,
        })
    return JSONResponse(status_code=400, content={
        "status": "error",
        "message": "Cron ya corriendo o sin event loop."
    })


@app.post("/api/v1/sync-stock/cron/stop", tags=["SINLI Sync"])
async def sync_stock_cron_stop():
    import sync_stock_sinli
    if sync_stock_sinli.stop_cron():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "Cron no estaba corriendo."
    })


@app.get("/api/v1/sync-stock/cron/status", tags=["SINLI Sync"])
async def sync_stock_cron_status():
    import sync_stock_sinli
    return JSONResponse(content=sync_stock_sinli.get_cron_status())


@app.post("/api/v1/sync-stock/marker-to-now", tags=["SINLI Sync"])
async def sync_stock_marker_to_now():
    """
    Setea ultimo_timestamp = NOW(). Usar SOLO después de terminar el
    backlog inicial — evita reprocesar todo en la siguiente corrida.
    """
    import sync_stock_sinli
    sync_stock_sinli._set_marker_to_now()
    return JSONResponse(content={"status": "ok",
                                  "marker": sync_stock_sinli.get_marker_info()})


@app.post("/api/v1/sync-stock/cegald-replace", tags=["SINLI Sync"])
async def sync_stock_cegald_replace(
    proveedor: str = Query(..., description="proveedor_email (ej. sinli@akal.com)"),
    dry_run: bool = Query(True, description="True = solo calcular, sin escribir"),
):
    """
    Reemplazo completo CEGALD para UN proveedor (spec Server A):
    lo presente en el ultimo CEGALD queda a 1 (via sync normal); lo que
    tiene stock en Odoo pero YA NO viene en el CEGALD se apaga (stock 0),
    SOLO en el almacen de ese proveedor.

    Salvaguardas: si presentes < 50% del stock actual, o el CEGALD tiene
    mas de 48h, NO se apaga nada (solo reporta). Empezar SIEMPRE con
    dry_run=true.
    """
    import threading
    import sys
    import sync_stock_sinli

    if sync_stock_sinli.get_cegald_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "CEGALD replacement ya esta corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                sync_stock_sinli.run_cegald_replacement(
                    proveedor, dry_run=dry_run)
            )
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={"status": "started",
                                  "proveedor": proveedor, "dry_run": dry_run})


@app.get("/api/v1/sync-stock/cegald-status", tags=["SINLI Sync"])
async def sync_stock_cegald_status():
    import sync_stock_sinli
    return JSONResponse(content=sync_stock_sinli.get_cegald_status())


@app.post("/api/v1/sync-stock/cegald-stop", tags=["SINLI Sync"])
async def sync_stock_cegald_stop():
    import sync_stock_sinli
    if sync_stock_sinli.stop_cegald():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No hay CEGALD job corriendo."
    })


# ─── Proveedores / almacenes (pausar, reactivar, alta) ───────────────

@app.get("/api/v1/proveedores", tags=["Proveedores"])
async def proveedores_listar(
    con_stats: bool = Query(True, description="totales en BD/Odoo + ultimo fichero"),
    con_odoo: bool = Query(True, description="consultar stock encendido en Odoo (mas lento)"),
):
    """
    Proveedores con almacen mapeado: totales en BD (libros / con stock),
    cuantos existen ya en Odoo, cuantos estan encendidos en su almacen,
    ultimo CEGALD y ultimo fichero recibido, y estado activo/pausado.
    Ademas, los que mandan libros pero NO tienen almacen.
    """
    import proveedores_admin
    provs = proveedores_admin.listar(con_stats=con_stats)
    if con_odoo and provs:
        try:
            encendidos = await proveedores_admin.stock_odoo_por_almacen(
                [p["warehouse_code"] for p in provs])
            for p in provs:
                p["encendidos_odoo"] = encendidos.get(p["warehouse_code"])
        except Exception as e:
            for p in provs:
                p["encendidos_odoo"] = None
            print(f"[Proveedores] stock Odoo FALLO: {type(e).__name__}: {e}")
    return JSONResponse(content={
        "proveedores": provs,
        "sin_mapear": proveedores_admin.sin_mapear(),
        "job": proveedores_admin.get_status(),
    })


@app.post("/api/v1/proveedores/pausar", tags=["Proveedores"])
async def proveedores_pausar(
    email: str = Query(..., description="proveedor_email"),
    dry_run: bool = Query(True, description="True = solo contar, sin escribir"),
    motivo: str | None = Query(None, description="ej. 'cierre verano'"),
):
    """
    Pausa un proveedor: deja de sincronizarse Y su stock en Odoo va a 0
    (solo en SU almacen). Con dry_run=true devuelve cuantos quants apagaria.
    Reversible con /reactivar, pero el stock solo vuelve con su proximo archivo.
    """
    import threading
    import sys
    import proveedores_admin

    if proveedores_admin.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay una pausa/alta corriendo."
        })

    if dry_run:
        return JSONResponse(content=await proveedores_admin.pausar(
            email, dry_run=True, motivo=motivo))

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                proveedores_admin.pausar(email, dry_run=False, motivo=motivo))
        finally:
            new_loop.close()

    threading.Thread(target=_run_in_thread, daemon=True).start()
    return JSONResponse(content={"status": "started", "proveedor": email,
                                  "dry_run": False, "motivo": motivo})


@app.post("/api/v1/proveedores/reactivar", tags=["Proveedores"])
async def proveedores_reactivar(
    email: str = Query(...),
    empujar: bool = Query(True, description="marcar sus libros para re-empuje"),
):
    """
    Quita la pausa y marca sus libros para que el sync vuelva a subir su
    stock en la proxima pasada. Con empujar=false solo quita la marca (el
    stock solo volveria para los libros cuya cantidad cambie).
    """
    import proveedores_admin
    res = proveedores_admin.reactivar(email, empujar=empujar)
    code = 400 if res.get("status") == "error" else 200
    return JSONResponse(status_code=code, content=res)


@app.post("/api/v1/proveedores/empujar-ahora", tags=["Proveedores"])
async def proveedores_empujar_ahora(email: str = Query(...)):
    """
    Marca los libros del proveedor (los que ya existen en Odoo) como
    cambiados ahora, para que el sync los empuje sin esperar a su proximo
    fichero. No cambia stock ni precio, solo el timestamp del marcapaginas.
    """
    import proveedores_admin
    res = proveedores_admin.forzar_resync(email)
    code = 400 if res.get("status") == "error" else 200
    return JSONResponse(status_code=code, content=res)


@app.post("/api/v1/proveedores/reparar-catalogo", tags=["Proveedores"])
async def proveedores_reparar_catalogo(
    email: str | None = Query(None, description="proveedor_email; vacio = todo el catalogo"),
    dry_run: bool = Query(True, description="True = solo contar"),
):
    """
    Arregla los dos estados que impiden que un libro lleve stock:
    (1) sin Track Inventory (is_storable=False) — Odoo rechaza sus quants;
    (2) variante archivada con plantilla activa — el sync no encuentra el
    product.product. Empezar siempre con dry_run=true.
    """
    import threading
    import sys
    import proveedores_admin

    if proveedores_admin.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay un job de proveedores corriendo."
        })

    if dry_run:
        return JSONResponse(content=await
            proveedores_admin.reparar_catalogo(email, dry_run=True))

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                proveedores_admin.reparar_catalogo(email, dry_run=False))
        finally:
            new_loop.close()

    threading.Thread(target=_run_in_thread, daemon=True).start()
    return JSONResponse(content={"status": "started", "proveedor": email or "TODOS"})


@app.post("/api/v1/proveedores/despertar-apagados", tags=["Proveedores"])
async def proveedores_despertar_apagados(
    email: str | None = Query(None, description="proveedor_email; vacio = todo el catalogo"),
    dry_run: bool = Query(True, description="True = solo contar"),
):
    """
    Enciende los libros que nacieron archivados y hoy ya no deberian estarlo.

    Un libro que un proveedor manda SIN precio se crea apagado, y eso es
    correcto. El problema es que nadie vuelve a mirarlo cuando el precio
    aparece: auto_scrape solo se fija en ISBNs que no estan en el espejo.

    No lo cubre `reparar-catalogo`, que busca variantes archivadas con la
    plantilla ACTIVA. Aqui la plantilla tambien esta archivada.

    Empezar siempre con dry_run=true.
    """
    import threading
    import sys
    import proveedores_admin

    if proveedores_admin.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay un job de proveedores corriendo."
        })

    if dry_run:
        return JSONResponse(content=await
            proveedores_admin.despertar_apagados(email, dry_run=True))

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                proveedores_admin.despertar_apagados(email, dry_run=False))
        finally:
            new_loop.close()

    threading.Thread(target=_run_in_thread, daemon=True).start()
    return JSONResponse(content={"status": "started", "accion": "despertar_apagados"})


@app.post("/api/v1/proveedores/conciliar", tags=["Proveedores"])
async def proveedores_conciliar(
    email: str | None = Query(None, description="proveedor_email; vacio = todos"),
    dry_run: bool = Query(True, description="True = solo contar lo que falta"),
):
    """
    Compara lo que DEBERIA tener stock (stock > 0 en BD, existe en Odoo,
    PVP >= 2,90) con los quants reales de cada almacen, y marca para
    re-empuje solo lo que falta. Detecta libros que entraron con stock y
    nunca cambiaron de cantidad: el sync no los mira y se quedan sin quant.
    AZETA queda fuera (su stock lo empuja su propio job).
    """
    import threading
    import sys
    import proveedores_admin

    if proveedores_admin.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay un job de proveedores corriendo."
        })

    if dry_run:
        return JSONResponse(content=await
            proveedores_admin.conciliar(email, dry_run=True))

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(
                proveedores_admin.conciliar(email, dry_run=False))
        finally:
            new_loop.close()

    threading.Thread(target=_run_in_thread, daemon=True).start()
    return JSONResponse(content={"status": "started", "proveedor": email or "TODOS"})


@app.post("/api/v1/proveedores/crear-nuevos", tags=["Proveedores"])
async def proveedores_crear_nuevos(
    email: str = Query(...),
    valor: bool = Query(..., description="True = crear sus libros nuevos en Odoo"),
):
    """
    Enciende/apaga la creacion automatica de los libros nuevos de un
    proveedor. En false, el ciclo diario ignora sus novedades (caso
    PODIPRINT: 100.000 titulos sin ficha en Casa del Libro).
    """
    import proveedores_admin
    res = proveedores_admin.set_crear_nuevos(email, valor)
    code = 400 if res.get("status") == "error" else 200
    return JSONResponse(status_code=code, content=res)


@app.get("/api/v1/proveedores/status", tags=["Proveedores"])
async def proveedores_status():
    """Estado del job de pausa (apagado de stock en curso)."""
    import proveedores_admin
    return JSONResponse(content=proveedores_admin.get_status())


@app.post("/api/v1/proveedores/stop", tags=["Proveedores"])
async def proveedores_stop():
    import proveedores_admin
    if proveedores_admin.stop():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No hay job de proveedores corriendo."
    })


@app.post("/api/v1/proveedores/alta", tags=["Proveedores"])
async def proveedores_alta(
    email: str = Query(..., description="proveedor_email tal como llega en el SINLI"),
    nombre: str = Query(..., description="nombre real, ej. PODIPRINT"),
    warehouse_code: str = Query(..., description="codigo de almacen, ej. POD01"),
    warehouse_name: str | None = Query(None, description="nombre del almacen (default: nombre)"),
):
    """
    Da de alta un proveedor: crea su almacen en Odoo si no existe, guarda el
    mapeo proveedor->almacen y corrige su nombre en la tabla proveedores.
    Idempotente.
    """
    import proveedores_admin
    res = await proveedores_admin.alta(email, nombre, warehouse_code,
                                        warehouse_name)
    code = 400 if res.get("status") == "error" else 200
    return JSONResponse(status_code=code, content=res)


# ─── Auditoría: event_log + resumen para la tab Auditoría ───────────

@app.get("/api/v1/audit/events", tags=["Auditoria"])
async def audit_events(
    categoria: str | None = Query(None),
    nivel: str | None = Query(None, description="info | error"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Eventos del event_log, mas reciente primero."""
    import audit_log
    audit_log.ensure_table()
    return JSONResponse(content={
        "events": audit_log.get_events(categoria=categoria, nivel=nivel,
                                        limit=limit, offset=offset),
    })


@app.get("/api/v1/audit/requests", tags=["Auditoria"])
async def audit_requests(
    limit: int = Query(100, ge=1, le=500),
    path_like: str | None = Query(None, description="filtro por path, ej. stock-cycle"),
):
    """
    Peticiones API entrantes (acciones POST/PUT/DELETE): quien llamo que
    endpoint (IP, usuario Basic, user-agent), con que query/body, status
    y duracion. Los GET de polling no se registran.
    """
    import audit_log
    audit_log.ensure_table()
    return JSONResponse(content={
        "requests": audit_log.get_api_requests(limit=limit, path_like=path_like),
    })


@app.get("/api/v1/audit/impacto-iva", tags=["Auditoria"])
async def audit_impacto_iva(
    dias: int = Query(180, ge=1, le=1460),
    sonda: bool = Query(False, description="solo mirar que campos y cuantas lineas hay"),
    pedido: str | None = Query(None, description="sonda de un pedido concreto, ej A001449"),
    detalle: bool = Query(False, description="devolver TODAS las lineas afectadas"),
    tolerancia: float = Query(0.05, ge=0.001, le=1.0),
):
    """
    Cuanto dinero se ha perdido DE VERDAD por cobrar el precio sin IVA.

    Esto no es la diferencia del catalogo -- esa es exposicion, no perdida.
    Aqui se miran las lineas de pedido ya vendidas y se compara lo cobrado
    contra el PVP real del feed de AZETA:

        perdida = (PVP real - precio cobrado) x unidades

    Solo cuenta las lineas donde lo cobrado se parece al PVP SIN IVA, que
    son las atribuibles a este fallo. Las que difieren por otra razon se
    cuentan aparte y NO se suman: meterlas inflaria la cifra.
    """
    from odoo_client import OdooClient
    import db as dbmod
    from datetime import datetime, timedelta

    desde = (datetime.now() - timedelta(days=dias)).strftime("%Y-%m-%d 00:00:00")
    out: dict[str, Any] = {"desde": desde, "dias": dias}

    try:
        async with OdooClient() as odoo:
            dominio = [["order_id.state", "in", ["sale", "done"]],
                       ["create_date", ">=", desde]]
            if pedido:
                # Sonda de un pedido concreto: sin filtro de fecha ni estado,
                # que lo que se quiere es ver la linea tal cual esta.
                dominio = [["order_id.name", "=", pedido]]
            out["lineas_totales"] = await odoo.search_count("sale.order.line", dominio)
            if sonda or pedido:
                muestra = await odoo.search_read(
                    "sale.order.line", dominio,
                    ["order_id", "product_id", "product_uom_qty",
                     "price_unit", "price_subtotal", "price_total",
                     "tax_ids", "create_date"], limit=8)
                out["muestra"] = muestra
                return JSONResponse(content=jsonable_encoder(out))

            lineas = await odoo.search_read(
                "sale.order.line", dominio,
                ["order_id", "product_id", "product_uom_qty",
                 "price_unit", "price_total", "create_date"], limit=100000)
            ids = sorted({(l["product_id"][0] if isinstance(l["product_id"], list)
                           else l["product_id"])
                          for l in lineas if l.get("product_id")})
            barcodes: dict[int, str] = {}
            for i in range(0, len(ids), 500):
                for p in await odoo.search_read(
                        "product.product", [["id", "in", ids[i:i + 500]]],
                        ["id", "barcode"]):
                    if p.get("barcode"):
                        barcodes[p["id"]] = str(p["barcode"]).strip()

        # Referencia: PVP e IVA del feed de AZETA
        ref: dict[str, tuple] = {}
        conn = dbmod.get_connection()
        cur = conn.cursor()
        try:
            dbmod.execute_query(cur, """
                SELECT isbn, pvp, iva FROM azeta_feed_descuentos
                WHERE pvp > 0 AND iva > 0
            """)
            ref = {r[0]: (float(r[1]), float(r[2])) for r in cur.fetchall()}
        finally:
            try:
                conn.close()
            except Exception:
                pass

        res = {"lineas": 0, "sin_barcode": 0, "sin_referencia": 0,
               "correctas": 0, "AFECTADAS": 0, "otras": 0,
               "unidades_afectadas": 0.0, "PERDIDA_EUR": 0.0,
               "otras_dif_eur": 0.0, "peores": [], "otras_detalle": []}
        for l in lineas:
            res["lineas"] += 1
            pid = (l["product_id"][0] if isinstance(l.get("product_id"), list)
                   else l.get("product_id"))
            cb = barcodes.get(pid)
            if not cb:
                res["sin_barcode"] += 1
                continue
            par = ref.get(cb)
            if not par:
                res["sin_referencia"] += 1
                continue
            pvp, iva = par
            base = round(pvp / (1 + iva / 100.0), 2)
            uds = float(l.get("product_uom_qty") or 0)
            # price_unit ES lo que cobro el marketplace.
            #
            # Odoo lo guarda como base imponible y le suma el 4% encima, asi
            # que su price_total es un numero que NO pago nadie. Comprobado
            # en el pedido A001449: nuestro feed publico 28,36, Odoo guarda
            # price_unit 28,36 y price_total 29,49, y el PVP del editor son
            # 29,50. Lo cobrado fueron 28,36.
            #
            # Primero compare contra price_total por evitar el error
            # contrario -- en Odoo price_unit es sin impuestos y el PVP los
            # lleva -- y eso daba 174 EUR cuando la cifra real es doce veces
            # mayor. El campo bueno es price_unit.
            cobrado = float(l.get("price_unit") or 0)
            if cobrado <= 0 or uds <= 0:
                continue
            dif = round(pvp - cobrado, 2)
            if abs(cobrado - pvp) <= tolerancia:
                res["correctas"] += 1
            elif abs(cobrado - base) <= tolerancia + 0.02:
                res["AFECTADAS"] += 1
                res["unidades_afectadas"] += uds
                res["PERDIDA_EUR"] += dif * uds
                if len(res["peores"]) < 2000:
                    res["peores"].append({
                        "isbn": cb, "pvp": pvp, "cobrado": cobrado,
                        "uds": uds, "perdida": round(dif * uds, 2),
                        "fecha": str(l.get("create_date"))[:10]})
            else:
                res["otras"] += 1
                res["otras_dif_eur"] += dif * uds
                if detalle and len(res["otras_detalle"]) < 3000:
                    res["otras_detalle"].append({
                        "isbn": cb, "pvp": pvp, "iva": iva, "cobrado": cobrado,
                        "uds": uds, "dif": round(dif * uds, 2),
                        "ratio": round(cobrado / pvp, 4) if pvp else None,
                        "fecha": str(l.get("create_date"))[:10]})
        res["PERDIDA_EUR"] = round(res["PERDIDA_EUR"], 2)
        res["otras_dif_eur"] = round(res["otras_dif_eur"], 2)
        res["peores"] = sorted(res["peores"], key=lambda x: -x["perdida"])
        if not detalle:
            res["peores"] = res["peores"][:50]
        out.update(res)
        out["aviso"] = ("PERDIDA_EUR solo suma las lineas cobradas al PVP sin "
                        "IVA. Las de 'otras' difieren por otra razon y no se "
                        "suman. 'sin_referencia' son libros que AZETA no "
                        "lleva: no se pueden verificar.")
        return JSONResponse(content=jsonable_encoder(out))
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:400]})


@app.get("/api/v1/audit/precios-sin-iva", tags=["Auditoria"])
async def audit_precios_sin_iva(
    tolerancia: float = Query(0.02, ge=0.001, le=0.5),
):
    """
    Que proveedores nos mandan el precio SIN IVA en el campo del precio CON
    IVA, y a cuantos libros afecta.

    Se contrasta contra el feed de AZETA, que es la unica fuente que trae el
    PVP y el tipo de IVA por separado y por tanto permite saber cual es el
    precio de verdad. Para cada libro que ambos tienen se mira si el precio
    del proveedor se parece al PVP (correcto) o al PVP sin IVA (mal).

    Un proveedor que manda la base imponible parece un 4% mas barato que los
    demas, asi que el catalogo lo elige SIEMPRE como el mas barato y acabamos
    vendiendo por debajo del PVP del editor. Detectado el 14/10/2026 por
    Sandra: pedidos anulados por diferencias de hasta 3 euros.
    """
    import asyncio as _a
    import db as dbmod

    def _trabajo():
        conn = dbmod.get_connection()
        cur = conn.cursor()
        try:
            dbmod.execute_query(cur, """
                SELECT lp.proveedor_email,
                       COUNT(*),
                       COUNT(*) FILTER (
                           WHERE ABS(lp.precio_con_iva - f.pvp) <= ?),
                       COUNT(*) FILTER (
                           WHERE ABS(lp.precio_con_iva
                                     - ROUND(f.pvp / (1 + f.iva/100.0), 2)) <= ?),
                       COUNT(*) FILTER (WHERE lp.stock_disponible > 0)
                FROM libros_proveedor lp
                JOIN azeta_feed_descuentos f
                  ON f.isbn = lp.isbn AND f.pvp > 0 AND f.iva > 0
                WHERE lp.precio_con_iva > 0
                GROUP BY lp.proveedor_email
                ORDER BY 2 DESC
            """, (tolerancia, tolerancia))
            filas = []
            for r in cur.fetchall():
                comunes = int(r[1] or 0)
                con, sin = int(r[2] or 0), int(r[3] or 0)
                filas.append({
                    "proveedor": r[0],
                    "libros_comparables": comunes,
                    "con_iva_ok": con,
                    "SIN_IVA": sin,
                    "pct_sin_iva": round(sin * 100.0 / comunes, 1) if comunes else None,
                    "ni_uno_ni_otro": comunes - con - sin,
                    "con_stock": int(r[4] or 0),
                    "veredicto": ("MANDA SIN IVA" if comunes and sin > con * 2
                                  else ("ok" if con >= sin else "mezclado")),
                })
            return {"tolerancia_eur": tolerancia,
                    "referencia": "feed de AZETA (PVP e IVA por separado)",
                    "proveedores": filas}
        finally:
            try:
                conn.close()
            except Exception:
                pass

    try:
        return JSONResponse(content=await _a.to_thread(_trabajo))
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})


@app.get("/api/v1/audit/trazabilidad", tags=["Auditoria"])
async def audit_trazabilidad(
    isbn: str = Query(..., description="ISBN/EAN a rastrear"),
    proveedor: str | None = Query(None, description="proveedor_email; vacio = todos"),
    dias: int = Query(30, ge=1, le=365, description="ventana de ficheros a listar"),
):
    """
    Que nos ha mandado cada proveedor sobre un ISBN, y cuando.

    Pensado para reclamar: cruza las tres fuentes que de verdad guardan
    evidencia y las devuelve crudas, con sus fechas.

      1. `libros_proveedor`  — lo que creemos hoy de ese libro.
      2. `cegald_isbns_v2`   — cada vez que el ISBN vino dentro de un
                               fichero. OJO: la tabla se poda y solo
                               conserva ~10 dias, asi que la ausencia de
                               filas antiguas NO prueba nada. El campo
                               `retencion` dice desde cuando hay datos.
      3. `sinli_auditoria`   — los ficheros recibidos del proveedor en la
                               ventana, con su numero de registros.

    La pregunta que contesta: "en los N ficheros que nos mandasteis entre
    tal y tal fecha, con X registros cada uno, este ISBN no aparece".
    """
    # datetime no esta importado a nivel de modulo en este fichero: cada
    # funcion que lo necesita se lo trae. Usarlo suelto daba NameError antes
    # del try, y eso sale como un 500 pelado sin traza en la respuesta.
    from datetime import datetime as _dt

    import db as dbmod

    isbn = (isbn or "").strip().replace("-", "")
    if not isbn:
        return JSONResponse(status_code=400, content={"error": "isbn requerido"})

    out: dict[str, Any] = {"isbn": isbn,
                           "generado_en": _dt.now().isoformat()}

    def _ser(v):
        """psycopg2 devuelve Decimal para los NUMERIC y JSONResponse no sabe
        serializarlo: sale un 500 pelado sin traza. Todo lo que no sea int,
        float, bool o None se pasa por str()."""
        if v is None or isinstance(v, (int, float, bool)):
            return v
        try:
            from decimal import Decimal
            if isinstance(v, Decimal):
                return float(v)
        except Exception:
            pass
        return str(v)

    conn = dbmod.get_connection()
    cur = conn.cursor()

    def _columnas(tabla: str) -> list[str]:
        """Las columnas reales de la tabla. Se consultan en vez de darlas
        por sabidas porque estas tablas las escribe el n8n del Server A y
        han cambiado de forma al menos una vez (de cegald_isbns a _v2)."""
        try:
            dbmod.execute_query(cur, """
                SELECT column_name FROM information_schema.columns
                WHERE table_name = ? ORDER BY ordinal_position
            """, (tabla,))
            return [r[0] for r in cur.fetchall()]
        except Exception:
            try: conn.rollback()
            except Exception: pass
            return []

    try:
        # 1. Lo que creemos hoy
        dbmod.execute_query(cur, """
            SELECT lp.proveedor_email, lp.stock_disponible, lp.precio_con_iva,
                   lp.stock_actualizado_en, lp.actualizado_en
            FROM libros_proveedor lp
            WHERE lp.isbn = ?
            ORDER BY lp.stock_disponible DESC
        """, (isbn,))
        out["proveedores"] = [{
            "proveedor_email": r[0], "stock_disponible": _ser(r[1]),
            "precio_con_iva": float(r[2]) if r[2] is not None else None,
            "stock_cambio_por_ultima_vez": str(r[3]) if r[3] else None,
            "fila_actualizada": str(r[4]) if r[4] else None,
        } for r in cur.fetchall()]

        # 2. Cada aparicion del ISBN dentro de un fichero
        cols = _columnas("cegald_isbns_v2")
        if cols:
            sel = ", ".join(cols)
            dbmod.execute_query(cur, f"""
                SELECT {sel} FROM cegald_isbns_v2
                WHERE isbn = ? ORDER BY registrado_en DESC
            """, (isbn,))
            out["apariciones_en_ficheros"] = [
                {c: _ser(v) for c, v in zip(cols, fila)}
                for fila in cur.fetchall()]
            dbmod.execute_query(cur, """
                SELECT MIN(registrado_en), MAX(registrado_en), COUNT(*)
                FROM cegald_isbns_v2
            """)
            r = cur.fetchone()
            out["retencion"] = {
                "tabla": "cegald_isbns_v2",
                "dato_mas_antiguo": str(r[0]) if r and r[0] else None,
                "dato_mas_reciente": str(r[1]) if r and r[1] else None,
                "filas_totales": int(r[2]) if r and r[2] is not None else None,
                "aviso": "La tabla se poda. Que no haya filas de una fecha "
                         "anterior al dato mas antiguo no prueba que el "
                         "proveedor no lo mandara: prueba que ya no lo "
                         "guardamos.",
            }
        else:
            out["apariciones_en_ficheros"] = []
            out["retencion"] = {"error": "cegald_isbns_v2 no accesible"}

        # 2b. Que ficheros de stock hemos ingerido de ese proveedor.
        # Logista manda 2-3 adjuntos por correo (PODSTK_<fecha>_1.TXT,
        # _2, _3...) y hasta que no se listan los nombres no hay forma de
        # saber si se cargan todos o solo el primero.
        if proveedor and cols:
            try:
                dbmod.execute_query(cur, """
                    SELECT archivo_nombre, COUNT(DISTINCT isbn),
                           MIN(registrado_en), MAX(registrado_en)
                    FROM cegald_isbns_v2
                    WHERE proveedor_email = ?
                    GROUP BY archivo_nombre
                    ORDER BY MAX(registrado_en) DESC
                """, (proveedor,))
                out["ficheros_de_stock_ingeridos"] = [{
                    "archivo": r[0], "isbns_distintos": int(r[1] or 0),
                    "primera_vez": str(r[2]) if r[2] else None,
                    "ultima_vez": str(r[3]) if r[3] else None,
                } for r in cur.fetchall()]
            except Exception as e:
                try: conn.rollback()
                except Exception: pass
                out["ficheros_de_stock_ingeridos"] = {
                    "error": f"{type(e).__name__}: {e}"[:200]}

        # 3. Los ficheros que nos mandaron en la ventana
        cols_a = _columnas("sinli_auditoria")
        if cols_a:
            pedidas = [c for c in ("proveedor", "email_canonico", "procesado_en",
                                   "file_type", "registros", "archivo_nombre",
                                   "email_asunto") if c in cols_a]
            sel = ", ".join(pedidas)
            intervalo = (f"NOW() - INTERVAL '{int(dias)} days'"
                         if dbmod.IS_POSTGRES
                         else f"datetime('now', '-{int(dias)} days')")
            filtro, args = "", ()
            if proveedor and "email_canonico" in cols_a:
                filtro, args = " AND email_canonico = ?", (proveedor,)
            dbmod.execute_query(cur, f"""
                SELECT {sel} FROM sinli_auditoria
                WHERE procesado_en >= {intervalo}{filtro}
                ORDER BY procesado_en DESC
            """, args)
            out["ficheros_recibidos"] = [
                {c: _ser(v) for c, v in zip(pedidas, fila)}
                for fila in cur.fetchall()]
            out["ventana_dias"] = dias
        else:
            out["ficheros_recibidos"] = []
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"[:300]
    finally:
        try: conn.close()
        except Exception: pass

    def _limpiar(o):
        if isinstance(o, dict):
            return {str(k): _limpiar(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [_limpiar(v) for v in o]
        return _ser(o)

    return JSONResponse(content=_limpiar(out))


@app.get("/api/v1/audit/cegalds", tags=["Auditoria"])
async def audit_cegalds():
    """
    Auditoría CEGALD por proveedor: último evento (goteo incluido),
    último CEGALD COMPLETO (corrida grande, >= max(500, 20% del stock)),
    su tamaño, total con stock y fantasmas (stock > 0 no reportado desde
    el último CEGALD completo).
    """
    import audit_log
    return JSONResponse(content={"cegalds": audit_log.get_cegald_overview()})


@app.get("/api/v1/audit/summary", tags=["Auditoria"])
async def audit_summary(days: int = Query(7, ge=1, le=30)):
    """
    Resumen para auditar: libros recibidos por dia/proveedor (BD),
    eventos por categoria/dia, stats de hoy, ultimo evento por categoria.
    """
    import audit_log
    audit_log.ensure_table()
    return JSONResponse(content=audit_log.get_summary(days=days))


@app.get("/api/v1/audit/stock-proveedor", tags=["Auditoria"])
async def audit_stock_proveedor():
    """
    Stock ENCENDIDO por proveedor (stock.quant con quantity>0 en su almacen).
    Los almacenes salen de proveedor_almacen_odoo, no de una lista fija: un
    proveedor nuevo aparece aqui solo. Consulta Odoo en paralelo. Solo
    productos activos (los apagados por la regla de precios no son
    publicables)."""
    import proveedores_admin
    provs = proveedores_admin.listar(con_stats=False)
    encendidos = await proveedores_admin.stock_odoo_por_almacen(
        [p["warehouse_code"] for p in provs])
    rows = [{"proveedor": p["nombre"], "almacen": p["warehouse_code"],
             "encendidos": encendidos.get(p["warehouse_code"])}
            for p in provs]
    rows.sort(key=lambda r: -(r["encendidos"] or 0))
    total = sum(r["encendidos"] for r in rows if r["encendidos"])
    return JSONResponse(content={"proveedores": rows, "total": total})


# ─── Recepciones: lo que los proveedores ya nos mandan ───────────────
# Server A guarda el detalle de albaranes, facturas, abonos y estados en
# sus tablas desde hace meses. Aqui no se leian. Esto solo lee.

@app.get("/api/v1/recepciones/inventario", tags=["Recepciones"])
async def recepciones_inventario():
    """
    Que hay de verdad en cada tabla: filas, desde cuando, cuantos
    proveedores y que valores trae la columna de estado.

    Primera parada antes de interpretar nada: los codigos de estado se
    miran aqui, no se dan por supuestos.
    """
    import recepciones
    return JSONResponse(content=await asyncio.to_thread(recepciones.inventario))


@app.get("/api/v1/recepciones/por-proveedor", tags=["Recepciones"])
async def recepciones_por_proveedor(
    tabla: str = Query("envios", description="envios | facturas | abonos | estados"),
    dias: int = Query(90, ge=1, le=3650),
):
    """Cuanto ha mandado cada proveedor en la ventana y cuando fue lo ultimo."""
    import recepciones
    return JSONResponse(content=await asyncio.to_thread(
        recepciones.por_proveedor, tabla, dias))


@app.get("/api/v1/recepciones/albaranes", tags=["Recepciones"])
async def recepciones_albaranes(
    proveedor: str | None = Query(None, description="proveedor_email"),
    isbn: str | None = Query(None, max_length=20),
    dias: int = Query(30, ge=1, le=3650),
    limit: int = Query(200, ge=1, le=5000),
):
    """Las lineas de albaran tal y como entraron: lo que dicen haber servido."""
    import recepciones
    return JSONResponse(content=await asyncio.to_thread(
        recepciones.albaranes, proveedor, isbn, dias, limit))


@app.get("/api/v1/recepciones/conciliacion", tags=["Recepciones"])
async def recepciones_conciliacion(
    dias: int = Query(90, ge=1, le=3650),
    proveedor: str | None = Query(None, description="proveedor_email"),
    solo_sin_factura: bool = Query(False, description="solo albaranes sin factura"),
    limit: int = Query(500, ge=1, le=5000),
):
    """
    Albaran contra factura: que nos han servido y que de eso esta facturado.

    La conciliacion del acta (pedido contra factura) necesita que primero
    salgan pedidos nuestros. Esta se puede hacer ya.
    """
    import recepciones
    return JSONResponse(content=await asyncio.to_thread(
        recepciones.conciliacion, dias, proveedor, solo_sin_factura, limit))


@app.get("/api/v1/recepciones/pendientes", tags=["Recepciones"])
async def recepciones_pendientes(
    proveedor: str | None = Query(None, description="proveedor_email"),
    limit: int = Query(300, ge=1, le=5000),
):
    """El ultimo estado que nos ha dado cada proveedor de cada ISBN."""
    import recepciones
    return JSONResponse(content=await asyncio.to_thread(
        recepciones.pendientes, proveedor, limit))


@app.post("/api/v1/pedidos/previsualizar", tags=["Pedidos"])
async def pedidos_previsualizar(payload: dict = Body(...)):
    """
    Arma un fichero de PEDIDO v07 y lo devuelve. NO envia nada a nadie.

    Para ver como queda antes de que exista el envio de verdad, y para
    ensenarselo al proveedor si pide una muestra. Cuerpo esperado:

        {"pedido": {"codigo": "KB0001", "tipo": "N"},
         "lineas": [{"isbn": "...", "titulo": "...", "cantidad": 1,
                     "precio_con_iva": 12.45, "origen": "C"}],
         "emisor":  {"codigo_sinli": "LIB12345", "email": "...", "nombre": "..."},
         "destino": {"codigo_sinli": "LIB00354", "email": "...", "nombre": "..."},
         "transmision": 1}
    """
    import pedidos_sinli
    try:
        r = pedidos_sinli.construir(
            payload.get("pedido") or {},
            payload.get("lineas") or [],
            payload.get("emisor") or {},
            payload.get("destino") or {},
            int(payload.get("transmision") or 1),
        )
    except pedidos_sinli.PedidoInvalido as e:
        return JSONResponse(status_code=400, content={
            "status": "error", "message": str(e)})
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})
    r.pop("bytes", None)
    r["lineas"] = r["contenido"].split("\r\n")[:-1]
    r["status"] = "ok"
    r["enviado"] = False
    return JSONResponse(content=r)


@app.get("/api/v1/compras/proveedor", tags=["Compras"])
async def compras_proveedor(
    isbn: str = Query(..., description="ISBN a comprar"),
    unidades: int = Query(1, ge=1, le=9999),
    exigir_fresco: bool = Query(
        False, description="Descarta tambien a quien va con retraso"),
):
    """
    A quien habria que comprarle este libro, y por que no a los demas.
    NO compra ni reserva nada: es la explicacion de la decision.
    """
    import seleccion_proveedor
    return JSONResponse(content=await asyncio.to_thread(
        seleccion_proveedor.elegir, isbn, unidades, None, exigir_fresco))


@app.get("/api/v1/compras/stock-compartido", tags=["Compras"])
async def compras_stock_compartido(
    minimo: int = Query(3, ge=2, le=16),
    limit: int = Query(200, ge=1, le=5000),
):
    """
    Que libros tiene mas de un proveedor y en que combinaciones. Es el
    trabajo previo que pide el acta y dice cuanto importa el orden de
    prioridad: donde solo hay un proveedor, no hay nada que ordenar.

    Consulta pesada (recorre libros_proveedor entera), no para refrescar
    en bucle.
    """
    import seleccion_proveedor
    return JSONResponse(content=await asyncio.to_thread(
        seleccion_proveedor.stock_compartido, minimo, limit))


@app.get("/api/v1/compras/matriz-proveedores", tags=["Compras"])
async def compras_matriz_proveedores():
    """
    Cuantos titulos comparte cada proveedor con cada otro.

    Dice a quien se le puede quitar un pedido sin quedarse sin el libro: los
    que comparten mucho compiten por el mismo titulo, y el que no comparte
    con nadie es insustituible.

    Consulta pesada (cruza libros_proveedor consigo misma), para cachear.
    """
    import seleccion_proveedor
    return JSONResponse(content=await asyncio.to_thread(
        seleccion_proveedor.matriz_proveedores))


def _azeta_responde(fn, *args, **kwargs):
    """Las llamadas a AZETA fallan por cosas previsibles; que se lean."""
    import azeta_pedidos
    try:
        return JSONResponse(content=fn(*args, **kwargs))
    except azeta_pedidos.AzetaError as e:
        return JSONResponse(status_code=400, content={
            "status": "error", "message": str(e)[:400]})
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})


@app.get("/api/v1/azeta/ws/estado", tags=["Compras"])
async def azeta_estado():
    """Si se puede hablar con AZETA y en que modo. No llama a nadie."""
    import azeta_pedidos
    return JSONResponse(content=azeta_pedidos.configurado())


@app.post("/api/v1/azeta/ws/stock", tags=["Compras"])
async def azeta_stock(payload: dict = Body(...)):
    """
    Que tiene AZETA ahora mismo, preguntado en vivo: {"eans": [...]}.

    Es la unica via para saberlo. Su stock no llega en el fichero diario
    como el de los demas, asi que en libros_proveedor esta vacio.
    """
    import azeta_pedidos
    eans = payload.get("eans") or payload.get("isbns") or []
    return await asyncio.to_thread(
        _azeta_responde, azeta_pedidos.consultar_stock, eans)


@app.post("/api/v1/azeta/ws/pedido", tags=["Compras"])
async def azeta_pedido(payload: dict = Body(...)):
    """
    Pedido a nuestro almacen. EN PRUEBAS salvo que se pida lo contrario.

    {"lineas": [{"ean", "cantidad", "id"}], "numero_transaccion": "...",
     "modo_pruebas": true, "forzar_envio": false}

    Un pedido real necesita ademas AZETA_WS_REAL=1 en el entorno: el
    esquema de AZETA da por REAL el pedido al que le falta modo_pruebas,
    y equivocarse aqui se anula por telefono.
    """
    import azeta_pedidos
    return await asyncio.to_thread(
        _azeta_responde, azeta_pedidos.pedido,
        payload.get("lineas") or [],
        payload.get("numero_transaccion") or "",
        bool(payload.get("forzar_envio")),
        payload.get("modo_pruebas", True) is not False,
        payload.get("dejar_pendientes", True) is not False,
        payload.get("reservar", True) is not False,
        bool(payload.get("reservar_completo")))


@app.post("/api/v1/azeta/ws/dropshipping", tags=["Compras"])
async def azeta_dropshipping(payload: dict = Body(...)):
    """
    AZETA sirve al cliente final. EN PRUEBAS salvo que se pida lo contrario.

    {"cliente": {nombre, direccion, codigo_postal, localidad, telefono,
     email}, "lineas": [{"ean", "cantidad", "pvp"}]}

    Esta modalidad NO deja pendientes: lo que no se reserve se cae del
    pedido. Conviene llamar en pruebas, mirar `reservados` y confirmar.
    """
    import azeta_pedidos
    return await asyncio.to_thread(
        _azeta_responde, azeta_pedidos.pedido_dropshipping,
        payload.get("cliente") or {},
        payload.get("lineas") or [],
        payload.get("pedido_cliente"),
        payload.get("modo_pruebas", True) is not False,
        bool(payload.get("reservar_completo")),
        payload.get("observaciones") or "")


@app.post("/api/v1/azeta/ws/anular", tags=["Compras"])
async def azeta_anular(payload: dict = Body(...)):
    """
    Anula un pedido en AZETA: {"codigo_pedido": "..."}.

    Solo hasta que entra en preparacion, asi que cuanto antes.
    """
    import azeta_pedidos
    return await asyncio.to_thread(
        _azeta_responde, azeta_pedidos.anular_pedido,
        payload.get("codigo_pedido") or payload.get("pedido_azeta") or "")


@app.get("/api/v1/compras/desde-pedidos", tags=["Compras"])
async def compras_desde_pedidos(
    exigir_fresco: bool = Query(False),
    desde: str | None = Query(None,
        description="AAAA-MM-DD; solo se compra lo vendido a partir de ese"
                    " dia. Por defecto, hoy"),
    con_ficheros: bool = Query(True, description="armar el PEDIDO de cada uno"),
):
    """
    La cadena entera en seco: ventas nuevas sin servir -> que hay que
    comprar -> a que proveedor -> fichero de pedido.

    Los atrasos NO entran: solo lo vendido desde la puesta en marcha. La
    cola vieja se resuelve a mano.

    NO ENVIA NADA. Hoy no estamos dados de alta como emisores SINLI en
    ningun proveedor, asi que esto deja los ficheros para mirarlos.
    """
    import compras_pedidos
    try:
        r = await asyncio.to_thread(
            compras_pedidos.plan_desde_pedidos, None, exigir_fresco,
            desde, con_ficheros)
    except ValueError as e:
        return JSONResponse(status_code=400, content={
            "status": "error", "message": str(e)[:300]})
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})
    return JSONResponse(content=r)


@app.get("/api/v1/compras/registro/esquema", tags=["Compras"])
async def compras_registro_esquema():
    """Columnas y restricciones reales de pedidos y lineas_pedido."""
    import compras_registro
    try:
        return JSONResponse(content=jsonable_encoder(
            await asyncio.to_thread(compras_registro.esquema)))
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})


@app.get("/api/v1/compras/codigos-sinli", tags=["Compras"])
async def compras_codigos_sinli():
    """El codigo SINLI de cada proveedor, sacado del asunto de sus ficheros."""
    import compras_registro

    def _hacer():
        conn = dbmod.get_connection()
        cur = conn.cursor()
        try:
            cur.execute("SELECT email_sinli, nombre, codigo_sinli FROM proveedores")
            provs = cur.fetchall()
        finally:
            conn.close()
        cods = compras_registro.codigos_sinli([p[0] for p in provs if p[0]])
        return {"status": "ok", "proveedores": [{
            "proveedor_email": e, "nombre": n, "en_tabla": c,
            **(cods.get(e) or {"codigo_sinli": None})} for e, n, c in provs]}
    try:
        return JSONResponse(content=jsonable_encoder(await asyncio.to_thread(_hacer)))
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})


def _recoger(dry_run: bool, desde: str | None, exigir_fresco: bool) -> dict:
    import compras_pedidos, compras_registro
    plan = compras_pedidos.plan_desde_pedidos(
        None, exigir_fresco, desde, con_ficheros=False)
    r = compras_registro.recoger(plan, dry_run=dry_run)
    r["plan"] = {k: plan.get(k) for k in (
        "fuente", "pedidos_sin_servir", "titulos_a_comprar",
        "unidades_a_comprar", "lineas_ya_pedidas")}
    r["sin_salida"] = plan.get("sin_salida") or []
    r["apartados_sin_isbn"] = plan.get("apartados_sin_isbn") or []
    r["avisos"] = (plan.get("avisos") or []) + r["avisos"]
    return r


def _ventas(con_nuevas: bool, desde: str | None) -> dict:
    import compras_pedidos, compras_registro
    plan = None
    aviso = None
    if con_nuevas:
        try:
            plan = compras_pedidos.plan_desde_pedidos(None, False, desde, con_ficheros=False)
        except Exception as e:
            aviso = f"No se han podido leer las ventas nuevas de Odoo: {type(e).__name__}"
    r = compras_registro.ventas(plan)
    if aviso:
        r["aviso"] = aviso
    return r


@app.get("/api/v1/compras/ventas", tags=["Compras"])
async def compras_ventas(
    con_nuevas: bool = Query(True, description="Incluir lo vendido que aun no esta en ninguna bolsa (lee Odoo)"),
    desde: str | None = Query(None),
):
    """Cada linea de venta de Odoo y su situacion: sin proveedor, por recoger, en bolsa, en Excel, llegada."""
    try:
        r = await asyncio.to_thread(_ventas, con_nuevas, desde)
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})
    return JSONResponse(content=jsonable_encoder(r))


@app.post("/api/v1/compras/ventas/{linea_venta}/asignar", tags=["Compras"])
async def compras_venta_asignar(linea_venta: int, payload: dict = Body(...)):
    """
    Mete (o mueve) una linea de venta en la bolsa abierta de un proveedor.
    Body: {"proveedor_email": "...", "pendiente": false, "venta": {...}}.
    `venta` solo hace falta si aun no esta en ninguna bolsa.
    """
    import compras_registro
    email = str(payload.get("proveedor_email") or "").strip()
    if not email:
        return JSONResponse(status_code=400, content={"status": "error", "message": "falta proveedor_email"})
    try:
        r = await asyncio.to_thread(compras_registro.asignar, linea_venta, email,
                                    payload.get("venta"), bool(payload.get("pendiente")))
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})
    return JSONResponse(status_code=400 if r.get("status") == "error" else 200,
                        content=jsonable_encoder(r))


@app.get("/api/v1/compras/excel", tags=["Compras"])
async def compras_excel(
    pedido_id: int | None = Query(None, description="Una bolsa; sin esto, todas con una hoja por proveedor"),
    estados: str = Query("borrador,generado"),
):
    """El Excel para revisar a mano antes de mandar nada a los proveedores."""
    import compras_registro
    from fastapi.responses import Response
    try:
        datos, nombre = await asyncio.to_thread(compras_registro.excel, pedido_id, estados)
    except LookupError as e:
        return JSONResponse(status_code=404, content={"status": "error", "message": str(e)})
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})
    return Response(content=datos,
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{nombre}"'})


@app.post("/api/v1/compras/recoger", tags=["Compras"])
async def compras_recoger(
    dry_run: bool = Query(True, description="Simulacro: lo hace todo y lo deshace"),
    desde: str | None = Query(None, description="AAAA-MM-DD; por defecto COMPRAS_DESDE u hoy"),
    exigir_fresco: bool = Query(False),
):
    """
    Ventas confirmadas en Odoo que aun no estan en ninguna bolsa -> a quien
    se le compra cada libro -> se suman a la bolsa abierta de ese proveedor
    (se abre si no hay). Idempotente. NO ENVIA NADA.
    """
    try:
        r = await asyncio.to_thread(_recoger, dry_run, desde, exigir_fresco)
    except ValueError as e:
        return JSONResponse(status_code=400, content={
            "status": "error", "message": str(e)[:300]})
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})
    return JSONResponse(content=jsonable_encoder(r))


# Nombre anterior, del 09/12/2026. Mismo comportamiento.
app.add_api_route("/api/v1/compras/registrar", compras_recoger,
                  methods=["POST"], tags=["Compras"])


@app.get("/api/v1/compras/pedidos", tags=["Compras"])
async def compras_pedidos_listar(
    estado: str | None = Query(None, description="borrador = bolsas abiertas; admite varios separados por coma"),
    proveedor: str | None = Query(None, description="proveedor_email"),
    limit: int = Query(100, ge=1, le=1000),
    con_lineas: bool = Query(True),
):
    """Bolsas y pedidos a proveedor, con sus lineas y de que ventas salen."""
    import compras_registro
    try:
        r = await asyncio.to_thread(
            compras_registro.listar, estado, proveedor, limit, con_lineas)
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})
    return JSONResponse(content=jsonable_encoder(r))


@app.post("/api/v1/compras/pedidos/{pedido_id}/generar", tags=["Compras"])
async def compras_pedido_generar(pedido_id: int):
    """
    Cierra la bolsa: le da numero de transmision SINLI, arma el PEDIDO v07 y
    la deja en `generado`, lista para mandar. NO LA MANDA.
    """
    import compras_registro
    try:
        r = await asyncio.to_thread(compras_registro.generar, pedido_id)
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})
    return JSONResponse(status_code=400 if r.get("status") == "error" else 200,
                        content=jsonable_encoder(r))


@app.get("/api/v1/compras/pedidos/{pedido_id}/fichero", tags=["Compras"])
async def compras_pedido_fichero(pedido_id: int,
                                 descargar: bool = Query(False, description="el .TXT en cp850")):
    """El fichero PEDIDO v07: el guardado si esta generado, vista previa si es bolsa."""
    import compras_registro
    from fastapi.responses import Response
    r = await asyncio.to_thread(compras_registro.fichero, pedido_id)
    if not r:
        return JSONResponse(status_code=404, content={
            "status": "error", "message": "no existe ese pedido"})
    if descargar:
        if not r.get("contenido"):
            return JSONResponse(status_code=400, content={
                "status": "error", "message": r.get("error") or "sin fichero"})
        nombre = r.get("fichero") or f"{r['codigo_pedido']}-borrador.TXT"
        return Response(
            content=r["contenido"].encode(r.get("codificacion") or "cp850", "replace"),
            media_type="text/plain; charset=cp850",
            headers={"Content-Disposition": f'attachment; filename="{nombre}"'})
    return JSONResponse(content=jsonable_encoder(r))


@app.get("/api/v1/compras/pedidos/{pedido_id}/conciliacion", tags=["Compras"])
async def compras_pedido_conciliacion(pedido_id: int):
    """Lo pedido contra lo que ha llegado en albaranes de ese proveedor."""
    import compras_registro
    try:
        r = await asyncio.to_thread(compras_registro.conciliar, pedido_id)
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})
    return JSONResponse(status_code=404 if r.get("status") == "error" else 200,
                        content=jsonable_encoder(r))
@app.post("/api/v1/compras/pedidos/{pedido_id}/azeta/comprobar", tags=["Compras"])
async def compras_azeta_comprobar(pedido_id: int):
    """AZETA en modo pruebas: que reservaria, que dejaria pendiente y a que precio. No compra."""
    import compras_registro
    try:
        r = await asyncio.to_thread(compras_registro.comprobar_azeta, pedido_id)
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})
    return JSONResponse(status_code=400 if r.get("status") == "error" else 200,
                        content=jsonable_encoder(r))


@app.post("/api/v1/compras/pedidos/{pedido_id}/azeta/enviar", tags=["Compras"])
async def compras_azeta_enviar(pedido_id: int):
    """El pedido DE VERDAD a AZETA. Necesita AZETA_WS_REAL=1."""
    import compras_registro
    try:
        r = await asyncio.to_thread(compras_registro.enviar_azeta, pedido_id)
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})
    return JSONResponse(status_code=400 if r.get("status") == "error" else 200,
                        content=jsonable_encoder(r))


@app.get("/api/v1/compras/pedidos/{pedido_id}/seguimiento", tags=["Compras"])
async def compras_pedido_seguimiento(pedido_id: int):
    """Por linea: pedido, reservado o pendiente en el proveedor y llegado en albaran."""
    import compras_registro
    try:
        r = await asyncio.to_thread(compras_registro.seguimiento, pedido_id)
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})
    return JSONResponse(status_code=404 if r.get("status") == "error" else 200,
                        content=jsonable_encoder(r))




@app.post("/api/v1/compras/pedidos/{pedido_id}/lineas/{linea_id}/quitar", tags=["Compras"])
async def compras_pedido_quitar_linea(pedido_id: int, linea_id: int):
    """Saca un libro de una bolsa abierta; sus ventas vuelven a quedar libres."""
    import compras_registro
    r = await asyncio.to_thread(compras_registro.quitar_linea, pedido_id, linea_id)
    return JSONResponse(status_code=400 if r.get("status") == "error" else 200,
                        content=r)


@app.post("/api/v1/compras/pedidos/{pedido_id}/anular", tags=["Compras"])
async def compras_pedido_anular(pedido_id: int, payload: dict = Body(default={})):
    """Anula una bolsa o un pedido generado sin enviar; sus ventas quedan libres."""
    import compras_registro
    r = await asyncio.to_thread(
        compras_registro.anular, pedido_id, (payload or {}).get("motivo", ""))
    return JSONResponse(status_code=400 if r.get("status") == "error" else 200,
                        content=r)


@app.post("/api/v1/compras/plan", tags=["Compras"])
async def compras_plan(payload: dict = Body(...)):
    """
    Lo mismo para una lista, agrupado por proveedor. Es el paso previo a
    generar los ficheros de pedido: dice que iria a cada uno, que se queda
    sin servir y quien no llega a su minimo. Cuerpo esperado:

        {"lineas": [{"isbn": "...", "unidades": 2}],
         "preferencia": ["email1", "email2"],
         "exigir_fresco": false}
    """
    import seleccion_proveedor
    lineas = payload.get("lineas") or []
    if not isinstance(lineas, list):
        return JSONResponse(status_code=400, content={
            "status": "error", "message": "lineas debe ser una lista"})
    if len(lineas) > 5000:
        return JSONResponse(status_code=400, content={
            "status": "error", "message": "maximo 5000 lineas por llamada"})
    pref = payload.get("preferencia")
    if pref is not None and not isinstance(pref, list):
        return JSONResponse(status_code=400, content={
            "status": "error", "message": "preferencia debe ser una lista"})
    try:
        r = await asyncio.to_thread(
            seleccion_proveedor.elegir_lote, lineas, pref,
            bool(payload.get("exigir_fresco")))
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:300]})
    r["status"] = "ok"
    r["comprado"] = False
    return JSONResponse(content=r)


# ─── Admin: schema info + forzar migraciones sin redeploy ────────────

@app.get("/api/v1/admin/schema-info", tags=["Admin"])
async def admin_schema_info(table: str = Query("odoo_books_mirror")):
    """
    Lista las columnas reales de una tabla. Usa esto para confirmar que
    el ALTER TABLE corrio (ej: que existan cdl_author, cdl_image_url, etc.)
    """
    import db as dbmod
    conn = dbmod.get_connection()
    cur = conn.cursor()
    try:
        if dbmod.IS_POSTGRES:
            dbmod.execute_query(cur, """
                SELECT column_name, data_type
                FROM information_schema.columns
                WHERE table_name = ?
                ORDER BY ordinal_position
            """, (table,))
            cols = [{"name": r[0], "type": r[1]} for r in cur.fetchall()]
        else:
            cur.execute(f"PRAGMA table_info({table})")
            cols = [{"name": r[1], "type": r[2]} for r in cur.fetchall()]
        return JSONResponse(content={"table": table, "columns": cols, "count": len(cols)})
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "error": f"{type(e).__name__}: {e}"
        })
    finally:
        conn.close()


@app.get("/api/v1/admin/inferred-categories-summary", tags=["Admin"])
async def admin_inferred_categories_summary(top_n: int = Query(50, ge=10, le=500)):
    """
    Resumen de inferred_categories en odoo_books_mirror + readiness por campo
    para el push a Odoo (Fase 2).

    Categorias:
      - total_books_with_categ, distinct_paths, distinct_leaves, distinct_roots
      - by_source, depth_distribution
      - top_paths (top_n por conteo), top_roots (top_n root por libros)

    Readiness para push a Odoo (cuantos libros AZETA tienen cada campo lleno):
      - azeta_books_total: libros AZETA enriquecidos (azeta_fetched_at NOT NULL)
      - with_description, with_weight, with_dimensions, with_image,
        with_price_eur, with_categ
      - fully_ready: libros que tienen TODO (desc + peso + dim + imagen +
        precio + categ) — listos para push sin lagunas
    """
    import db as dbmod
    conn = dbmod.get_connection()
    cur = conn.cursor()
    try:
        out: dict = {}

        # Total libros con categoria
        dbmod.execute_query(cur, """
            SELECT COUNT(*) FROM odoo_books_mirror
            WHERE inferred_categories IS NOT NULL AND inferred_categories <> ''
        """)
        out["total_books_with_categ"] = int(cur.fetchone()[0])

        # Distinct paths
        dbmod.execute_query(cur, """
            SELECT COUNT(DISTINCT inferred_categories) FROM odoo_books_mirror
            WHERE inferred_categories IS NOT NULL AND inferred_categories <> ''
        """)
        out["distinct_paths"] = int(cur.fetchone()[0])

        # Por inferred_source
        dbmod.execute_query(cur, """
            SELECT COALESCE(inferred_source, 'unknown') AS src, COUNT(*) AS n
            FROM odoo_books_mirror
            WHERE inferred_categories IS NOT NULL AND inferred_categories <> ''
            GROUP BY COALESCE(inferred_source, 'unknown')
            ORDER BY n DESC
        """)
        out["by_source"] = [{"source": r[0], "books": int(r[1])} for r in cur.fetchall()]

        # Top N paths por conteo
        dbmod.execute_query(cur, """
            SELECT inferred_categories AS path, COUNT(*) AS n
            FROM odoo_books_mirror
            WHERE inferred_categories IS NOT NULL AND inferred_categories <> ''
            GROUP BY inferred_categories
            ORDER BY n DESC
            LIMIT ?
        """, (top_n,))
        out["top_paths"] = [
            {"path": r[0], "books": int(r[1])} for r in cur.fetchall()
        ]

        # Para distribución de profundidad y top roots: cargar todos los paths
        # con conteo (suele ser <100k filas, manejable en memoria)
        dbmod.execute_query(cur, """
            SELECT inferred_categories AS path, COUNT(*) AS n
            FROM odoo_books_mirror
            WHERE inferred_categories IS NOT NULL AND inferred_categories <> ''
            GROUP BY inferred_categories
        """)
        all_paths = cur.fetchall()

        # Distribucion de profundidad (cuantos " > " hay)
        depth_dist: dict[int, int] = {}
        leaves: set[str] = set()
        roots_count: dict[str, int] = {}
        for path, n in all_paths:
            parts = [p.strip() for p in path.split(" > ") if p.strip()]
            if not parts:
                continue
            d = len(parts)
            depth_dist[d] = depth_dist.get(d, 0) + 1
            leaves.add(parts[-1])
            roots_count[parts[0]] = roots_count.get(parts[0], 0) + int(n)
        out["distinct_leaves"] = len(leaves)
        out["distinct_roots"] = len(roots_count)
        out["depth_distribution"] = [
            {"depth": k, "distinct_paths": v}
            for k, v in sorted(depth_dist.items())
        ]
        out["top_roots"] = [
            {"root": k, "books_total": v}
            for k, v in sorted(roots_count.items(), key=lambda x: -x[1])[:top_n]
        ]

        # ── Readiness por campo (libros AZETA con cada dato lleno) ──
        # NULLIF para tratar string vacio como NULL en TEXT columns.
        dbmod.execute_query(cur, """
            SELECT
              COUNT(*) FILTER (WHERE azeta_fetched_at IS NOT NULL)                                     AS azeta_total,
              COUNT(*) FILTER (WHERE azeta_fetched_at IS NOT NULL AND NULLIF(description, '')   IS NOT NULL) AS with_description,
              COUNT(*) FILTER (WHERE azeta_fetched_at IS NOT NULL AND NULLIF(cdl_weight, '')    IS NOT NULL) AS with_weight,
              COUNT(*) FILTER (WHERE azeta_fetched_at IS NOT NULL AND NULLIF(cdl_height, '')    IS NOT NULL
                                                                  AND NULLIF(cdl_width, '')     IS NOT NULL) AS with_dimensions,
              COUNT(*) FILTER (WHERE azeta_fetched_at IS NOT NULL AND NULLIF(cdl_image_url, '') IS NOT NULL) AS with_image,
              COUNT(*) FILTER (WHERE azeta_fetched_at IS NOT NULL AND azeta_price_eur            IS NOT NULL) AS with_price_eur,
              COUNT(*) FILTER (WHERE azeta_fetched_at IS NOT NULL AND NULLIF(inferred_categories, '') IS NOT NULL) AS with_categ,
              COUNT(*) FILTER (WHERE azeta_fetched_at IS NOT NULL
                                AND NULLIF(description, '')         IS NOT NULL
                                AND NULLIF(cdl_weight, '')          IS NOT NULL
                                AND NULLIF(cdl_height, '')          IS NOT NULL
                                AND NULLIF(cdl_width, '')           IS NOT NULL
                                AND NULLIF(cdl_image_url, '')       IS NOT NULL
                                AND azeta_price_eur                 IS NOT NULL
                                AND NULLIF(inferred_categories, '') IS NOT NULL) AS fully_ready
            FROM odoo_books_mirror
        """)
        r = cur.fetchone()
        total = int(r[0] or 0)

        def _pct(n: int) -> str:
            return f"{(n/total*100):.1f}%" if total else "0.0%"

        ready = {
            "azeta_books_total": total,
            "with_description":  {"n": int(r[1] or 0), "pct": _pct(int(r[1] or 0))},
            "with_weight":       {"n": int(r[2] or 0), "pct": _pct(int(r[2] or 0))},
            "with_dimensions":   {"n": int(r[3] or 0), "pct": _pct(int(r[3] or 0))},
            "with_image":        {"n": int(r[4] or 0), "pct": _pct(int(r[4] or 0))},
            "with_price_eur":    {"n": int(r[5] or 0), "pct": _pct(int(r[5] or 0))},
            "with_categ":        {"n": int(r[6] or 0), "pct": _pct(int(r[6] or 0))},
            "fully_ready":       {"n": int(r[7] or 0), "pct": _pct(int(r[7] or 0))},
        }
        out["readiness_for_odoo"] = ready

        return JSONResponse(content=out)
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "error": f"{type(e).__name__}: {e}"
        })
    finally:
        conn.close()


@app.get("/api/v1/admin/stock-debug", tags=["Admin"])
async def admin_stock_debug(isbn: str = Query(..., description="ISBN/barcode a inspeccionar")):
    """
    Devuelve el estado de un ISBN en BD (libros_proveedor + mirror) y en
    Odoo (product.template + product.product + stock.quant en todas las
    locations). Util para validar cualquier desincronización.
    """
    import db as dbmod
    from odoo_client import OdooClient

    isbn = (isbn or "").strip()
    if not isbn:
        return JSONResponse(status_code=400, content={"error": "isbn requerido"})

    out: dict[str, Any] = {"isbn": isbn}
    conn = dbmod.get_connection()
    cur = conn.cursor()
    try:
        # 1. libros_proveedor
        dbmod.execute_query(cur, """
            SELECT proveedor_email, stock_disponible, stock_actualizado_en,
                   precio_con_iva, actualizado_en
            FROM libros_proveedor WHERE isbn = ?
            ORDER BY proveedor_email
        """, (isbn,))
        out["libros_proveedor"] = [{
            "proveedor_email": r[0], "stock_disponible": r[1],
            "stock_actualizado_en": str(r[2]) if r[2] else None,
            "precio_con_iva": float(r[3]) if r[3] is not None else None,
            "actualizado_en": str(r[4]) if r[4] else None,
        } for r in cur.fetchall()]

        # 1b. catalogo publicable: lo que se publica de verdad. Sin esto
        #     no se puede responder "por que el cliente pago X", que es la
        #     pregunta que llega cada vez que alguien revisa un pedido.
        try:
            dbmod.execute_query(cur, """
                SELECT stock, precio_marketplace, precio_odoo, precio_coste,
                       proveedor, confirmado_en
                FROM catalogo_publicable WHERE isbn = ?
            """, (isbn,))
            r = cur.fetchone()
            out["catalogo_publicable"] = ({
                "stock": r[0],
                "precio_marketplace": float(r[1]) if r[1] is not None else None,
                "precio_web": float(r[2]) if r[2] is not None else None,
                "precio_coste": float(r[3]) if r[3] is not None else None,
                "proveedor": r[4],
                "confirmado_en": str(r[5]) if r[5] else None,
            } if r else None)
        except Exception as e:
            out["catalogo_publicable"] = {"error": str(e)[:120]}

        # 1c. el PVP de referencia y, si la hay, su version ajustada al margen
        try:
            dbmod.execute_query(cur, """
                SELECT pvp, iva, origen, descuento, pvp_ajustado, dudoso, motivo
                FROM pvp_referencia WHERE isbn = ?
            """, (isbn,))
            r = cur.fetchone()
            out["pvp_referencia"] = ({
                "pvp": float(r[0]) if r[0] is not None else None,
                "iva": float(r[1]) if r[1] is not None else None,
                "origen": r[2],
                "descuento": float(r[3]) if r[3] is not None else None,
                "pvp_ajustado": float(r[4]) if r[4] is not None else None,
                "dudoso": r[5], "motivo": r[6],
            } if r else None)
        except Exception as e:
            out["pvp_referencia"] = {"error": str(e)[:120]}

        # 2. mirror
        dbmod.execute_query(cur, """
            SELECT odoo_id, name, list_price, azeta_fetched_at,
                   azeta_price_eur, supplier_names
            FROM odoo_books_mirror WHERE barcode = ?
        """, (isbn,))
        r = cur.fetchone()
        out["mirror"] = {
            "odoo_id": r[0], "name": r[1],
            "list_price": float(r[2]) if r[2] is not None else None,
            "azeta_fetched_at": str(r[3]) if r[3] else None,
            "azeta_price_eur": float(r[4]) if r[4] is not None else None,
            "supplier_names": r[5],
        } if r else None

        # 3. mapeo proveedor->warehouse
        dbmod.execute_query(cur, """
            SELECT proveedor_email, warehouse_code, nombre_proveedor
            FROM proveedor_almacen_odoo
        """)
        out["proveedor_warehouse_map"] = {
            r[0]: {"code": r[1], "nombre": r[2]} for r in cur.fetchall()
        }

        # 4. errores recientes para este ISBN
        dbmod.execute_query(cur, """
            SELECT mensaje_error, proveedor_email, creado_en, intentos
            FROM sync_errores WHERE isbn = ?
            ORDER BY creado_en DESC LIMIT 10
        """, (isbn,))
        out["sync_errores"] = [{
            "mensaje": r[0], "proveedor": r[1],
            "cuando": str(r[2]), "intentos": r[3],
        } for r in cur.fetchall()]
    finally:
        conn.close()

    # 5. Odoo: template + variantes + quants en TODAS las locations
    try:
        async with OdooClient() as odoo:
            templates = await odoo.search_read(
                "product.template", [["barcode", "=", isbn]],
                ["id", "name", "list_price", "categ_id", "weight",
                 "qty_available"], limit=5,
            )
            out["odoo_templates"] = []
            for t in templates:
                tmpl_entry: dict = {
                    "id": t["id"], "name": t["name"],
                    "list_price": t["list_price"],
                    "qty_available_total": t.get("qty_available"),
                    "weight": t.get("weight"),
                    "categ_id": t.get("categ_id"),
                    "variants": [],
                }
                variants = await odoo.search_read(
                    "product.product",
                    [["product_tmpl_id", "=", t["id"]]],
                    ["id", "name"], limit=10,
                )
                for v in variants:
                    quants = await odoo.search_read(
                        "stock.quant",
                        [["product_id", "=", v["id"]]],
                        ["id", "location_id", "quantity",
                         "inventory_quantity", "write_date"],
                    )
                    tmpl_entry["variants"].append({
                        "product_id": v["id"], "name": v["name"],
                        "quants": [{
                            "id": q["id"],
                            "location": q["location_id"],
                            "quantity": q["quantity"],
                            "inventory_quantity": q["inventory_quantity"],
                            "write_date": q["write_date"],
                            "synced": abs(float(q["quantity"] or 0)
                                          - float(q["inventory_quantity"] or 0)) < 0.01,
                        } for q in quants],
                    })
                out["odoo_templates"].append(tmpl_entry)
    except Exception as e:
        out["odoo_error"] = f"{type(e).__name__}: {e}"

    return JSONResponse(content=out)


@app.get("/api/v1/audit/quants-negativos", tags=["Auditoria"])
async def audit_quants_negativos(limite: int = Query(200, ge=1, le=2000)):
    """
    Los quants en negativo de Odoo, por ubicacion.

    Cada uno es una entrega servida contra un almacen que no tenia la
    unidad, o sea un libro vendido que no existia. Hasta ahora no habia
    forma de contarlos desde aqui y el dano era invisible: se detectaban de
    uno en uno, mirando fichas a mano.
    """
    from odoo_client import OdooClient
    async with OdooClient() as odoo:
        filas = await odoo.search_read(
            "stock.quant",
            [["location_id.usage", "=", "internal"], ["quantity", "<", 0]],
            ["product_tmpl_id", "location_id", "quantity", "write_date"],
            limit=limite, order="write_date desc")
    por_ubicacion: dict[str, dict] = {}
    for f in filas:
        loc = f.get("location_id")
        nombre = loc[1] if isinstance(loc, list) else str(loc)
        d = por_ubicacion.setdefault(nombre, {"quants": 0, "unidades": 0.0})
        d["quants"] += 1
        d["unidades"] = round(d["unidades"] + (f.get("quantity") or 0.0), 2)
    return JSONResponse(content={
        "total_devuelto": len(filas),
        "tope_consultado": limite,
        "por_ubicacion": dict(sorted(por_ubicacion.items(),
                                     key=lambda kv: kv[1]["quants"],
                                     reverse=True)),
        "ultimos": [{
            "producto": (f["product_tmpl_id"][1]
                         if isinstance(f.get("product_tmpl_id"), list) else None),
            "ubicacion": (f["location_id"][1]
                          if isinstance(f.get("location_id"), list) else None),
            "cantidad": f.get("quantity"),
            "cuando": f.get("write_date"),
        } for f in filas[:40]],
    })


@app.post("/api/v1/reservas", tags=["Reservas"])
async def reserva_crear(
    isbn: str = Query(..., min_length=8, max_length=20),
    canal: str = Query(..., max_length=30, description="cdl | fnac | shopify"),
    pedido: str = Query("", max_length=60),
    unidades: int = Query(1, ge=1, le=50),
):
    """
    Reserva unidades vendidas hasta que el proveedor vuelva a mandar fichero.

    Para llamarla en cuanto entra un pedido. Devuelve la cantidad que queda
    disponible YA con la reserva restada, que es el numero que hay que
    empujar al otro marketplace: asi el bloqueo cruzado manda "quedan 4" en
    vez de "quedan 0".

    Se libera sola cuando confirmado_en del catalogo pasa de creada_en -o
    sea, cuando llega fichero fresco de ese proveedor con ese ISBN, que ya
    incorpora la venta- y como tope a las RESERVA_TTL_HORAS.

    Es idempotente por (isbn, canal, pedido): reintentar el workflow no
    reserva dos veces.
    """
    import db
    import catalogo_publicable as cp
    cp.ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        if pedido:
            db.execute_query(cur, f"""
                SELECT id FROM {cp.TABLA_RESERVAS}
                WHERE isbn = ? AND canal = ? AND pedido = ?
                  AND liberada_en IS NULL
            """, (isbn, canal, pedido))
            ya = cur.fetchone()
        else:
            ya = None
        if not ya:
            db.execute_query(cur, f"""
                INSERT INTO {cp.TABLA_RESERVAS} (isbn, canal, pedido, unidades)
                VALUES (?, ?, ?, ?)
            """, (isbn, canal, pedido, unidades))
        db.execute_query(cur, f"""
            SELECT COALESCE(c.stock, 0),
                   COALESCE((SELECT SUM(r.unidades) FROM {cp.TABLA_RESERVAS} r
                             WHERE r.isbn = ? AND r.liberada_en IS NULL), 0)
            FROM (SELECT 1) z
            LEFT JOIN {cp.TABLA} c ON c.isbn = ?
        """, (isbn, isbn))
        publicado, reservadas = cur.fetchone()
        conn.commit()
    except Exception as e:
        conn.rollback()
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:200]})
    finally:
        conn.close()
    # El stock de la tabla es el del ultimo refresco y ya lleva restadas las
    # reservas que existian entonces. Para el numero de AHORA se resta solo
    # lo reservado despues, asi que se calcula sobre el bruto de la tabla.
    disponible = max(0, int(publicado))
    return JSONResponse(content={
        "status": "ok", "isbn": isbn, "canal": canal, "pedido": pedido,
        "reservadas_abiertas": int(reservadas),
        "disponible_para_publicar": disponible,
        "ya_existia": bool(ya),
        "nota": "Empuja 'disponible_para_publicar' al otro canal. La reserva "
                "se suelta cuando llegue fichero del proveedor."})


@app.post("/api/v1/reservas/liberar", tags=["Reservas"])
async def reserva_liberar(
    isbn: str = Query(..., min_length=8, max_length=20),
    canal: str = Query("", max_length=30),
    pedido: str = Query("", max_length=60),
):
    """
    Suelta una reserva a mano. Para cuando el pedido se cancela y la unidad
    vuelve a estar disponible sin esperar al fichero del proveedor.
    """
    import db
    import catalogo_publicable as cp
    cp.ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        extra, params = "", [isbn]
        if canal:
            extra += " AND canal = ?"
            params.append(canal)
        if pedido:
            extra += " AND pedido = ?"
            params.append(pedido)
        db.execute_query(cur, f"""
            UPDATE {cp.TABLA_RESERVAS}
            SET liberada_en = NOW(), motivo = 'liberada a mano'
            WHERE isbn = ? AND liberada_en IS NULL{extra}
        """, tuple(params))
        n = cur.rowcount or 0
        conn.commit()
    finally:
        conn.close()
    return JSONResponse(content={"status": "ok", "liberadas": n})


@app.get("/api/v1/reservas", tags=["Reservas"])
async def reservas_listar(limite: int = Query(100, ge=1, le=1000),
                          solo_abiertas: bool = Query(True)):
    """Las reservas, para vigilar que se sueltan."""
    import db
    import catalogo_publicable as cp
    cp.ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        filtro = "WHERE r.liberada_en IS NULL" if solo_abiertas else ""
        db.execute_query(cur, f"""
            SELECT r.isbn, r.canal, r.pedido, r.unidades, r.creada_en,
                   r.liberada_en, r.motivo, c.stock, c.confirmado_en
            FROM {cp.TABLA_RESERVAS} r
            LEFT JOIN {cp.TABLA} c ON c.isbn = r.isbn
            {filtro}
            ORDER BY r.creada_en DESC
            LIMIT {int(limite)}
        """)
        cols = [d[0] for d in cur.description]
        filas = [dict(zip(cols, r)) for r in cur.fetchall()]
        db.execute_query(cur, f"""
            SELECT COUNT(*), COALESCE(SUM(unidades),0)
            FROM {cp.TABLA_RESERVAS} WHERE liberada_en IS NULL
        """)
        n, uds = cur.fetchone()
    finally:
        conn.close()
    return JSONResponse(content=jsonable_encoder({
        "abiertas": n, "unidades_reservadas": uds,
        "ttl_horas": cp.RESERVA_TTL_HORAS, "reservas": filas}))


@app.post("/api/v1/audit/libro-fallido/deshacer", tags=["Auditoria"])
async def audit_deshacer_libro_fallido(
    isbn: str = Query(..., min_length=8, max_length=20)):
    """
    Levanta el castigo de un libro marcado por error.

    Existe porque el filtro que decide "esto fallo por falta de stock" es
    ambiguo del lado del marketplace, y un falso positivo deja el libro sin
    ofertarse. Con esto, equivocarse cuesta una llamada.
    """
    import db
    import catalogo_publicable as cp
    cp.ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        db.execute_query(cur, f"""
            UPDATE {cp.TABLA_FALLIDOS} SET resuelto_en = NOW()
            WHERE isbn = ? AND resuelto_en IS NULL
        """, (isbn,))
        n = cur.rowcount or 0
        conn.commit()
    finally:
        conn.close()
    return JSONResponse(content={
        "status": "ok", "isbn": isbn, "castigos_levantados": n,
        "nota": "Vuelve a ofertarse en el refresco siguiente del catalogo."})


@app.post("/api/v1/audit/libro-fallido", tags=["Auditoria"])
async def audit_marcar_libro_fallido(
    isbn: str = Query(..., min_length=8, max_length=20),
    motivo: str = Query("cancelado_marketplace", max_length=120),
):
    """
    Marca un libro como vendido sin estar. Para que n8n lo llame cuando un
    pedido se cancela o entra en incidencia por falta de stock.

    Es la segunda fuente de libro_fallido, y existe para que el registro no
    dependa del quant negativo de Odoo. Ese negativo es un efecto colateral
    de validar el albaran contra un almacen vacio: en cuanto se deje de
    hacer, desaparece la senal. La cancelacion del marketplace es el hecho
    real -"esto no se pudo servir"- y no depende de como se descuente.

    Se guarda el stock que el proveedor declara AHORA, que es lo que luego
    permite soltarlo solo: el castigo se levanta cuando ese numero cambie,
    no cuando el proveedor vuelva a mandar el libro.
    """
    import db
    import catalogo_publicable as cp
    cp.ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        db.execute_query(cur, f"""
            INSERT INTO {cp.TABLA_FALLIDOS}
                (isbn, proveedor_email, stock_declarado, odoo_id)
            SELECT ?, COALESCE(lp.proveedor_email, ''), lp.stock_disponible,
                   (SELECT odoo_id FROM odoo_books_mirror WHERE barcode = ?)
            FROM (SELECT 1) z
            LEFT JOIN LATERAL (
                SELECT proveedor_email, stock_disponible
                FROM libros_proveedor lp2
                WHERE lp2.isbn = ? AND lp2.stock_disponible > 0
                ORDER BY precio_con_iva NULLS LAST, proveedor_email
                LIMIT 1
            ) lp ON true
            ON CONFLICT (isbn, proveedor_email) DO UPDATE SET
                visto_por_ultima = NOW(),
                veces = {cp.TABLA_FALLIDOS}.veces + 1,
                stock_declarado = EXCLUDED.stock_declarado,
                resuelto_en = NULL
        """, (isbn, isbn, isbn))
        conn.commit()
        db.execute_query(cur, f"""
            SELECT proveedor_email, stock_declarado, veces
            FROM {cp.TABLA_FALLIDOS} WHERE isbn = ? AND resuelto_en IS NULL
        """, (isbn,))
        filas = cur.fetchall()
    except Exception as e:
        conn.rollback()
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:200]})
    finally:
        conn.close()
    try:
        import audit_log
        audit_log.log_event("catalogo_publicable", "libro_fallido",
                            f"{isbn} marcado como vendido sin stock ({motivo})",
                            detalle={"isbn": isbn, "motivo": motivo})
    except Exception:
        pass
    return JSONResponse(content={
        "status": "ok", "isbn": isbn, "motivo": motivo,
        "registros": [{"proveedor": r[0], "stock_declarado": r[1],
                       "veces": r[2]} for r in filas],
        "nota": "No se ofertara hasta que el proveedor cambie ese numero."})


@app.post("/api/v1/marketplace/olvidar-envio", tags=["Marketplace"])
async def marketplace_olvidar_envio(
    payload: dict = Body(...),
    marketplace: str = Query("cdl", description="cdl | fnac | ambos"),
    dry_run: bool = Query(True, description="True = solo contar, sin borrar"),
    saltar_rechazados: bool = Query(
        True, description="No reenviar lo que CdL ya rechazo por 'does not exist'"),
    permitir_huerfanas: bool = Query(
        False, description="Borrar tambien las que el catalogo da a 0 (crea huerfanas)"),
):
    """
    Borra el estado guardado de unos SKU para que el delta vuelva a enviarlos.

    El problema que resuelve: publicamos por delta contra mirakl_offer_state /
    fnac_offer_state, que guardan LO QUE MANDAMOS, no lo que el marketplace
    aplico. Si un envio de "cantidad 0" falla, la tabla dice 0 y el catalogo
    dice 0: coinciden, asi que el delta no lo reintenta jamas y la oferta se
    queda viva alli para siempre. Borrando la fila, el SKU vuelve a parecer
    nuevo y se reenvia con el valor que tenga el catalogo AHORA.

    Pensado para que el workflow de revision de imports lo llame con los SKU
    de un import que fallo.

    OJO con que se le manda. NO hay que pasarle cdl_sku_rechazado entero: son
    111.533 SKU con stock que CdL rechaza por "The product does not exist"
    -el 95 % print-on-demand de Podiprint y Logista- y reenviarlos crearia un
    bucle de seis cifras en cada vuelta. Por eso saltar_rechazados viene a
    true: filtra por defecto lo que ya se sabe que no existe alli.

    Acepta el EAN pelado o el SKU con prefijo (KALAMO-978...). Las tablas de
    estado guardan el EAN pelado -verificado: 0 filas con prefijo-, asi que
    el prefijo se quita aqui y no en el llamante.

    CUIDADO con lo que este endpoint NO sirve para arreglar, que es como se
    escribio la primera version. El WHERE del feed es:

        (m.sku IS NULL AND f.cantidad > 0) OR (m.sku IS NOT NULL AND ...)

    Si el catalogo da el libro a 0 y le borramos la fila del espejo, queda
    m.sku IS NULL con cantidad 0: no cumple ninguna de las dos ramas y la
    oferta pasa a ser INALCANZABLE. Es decir, borrar la fila de algo agotado
    convierte una oferta fantasma en una oferta fantasma permanente, que es
    justo lo contrario de lo que se busca. Medido el 16/09/2026: las 566 de
    CdL y 6 de Fnac "resueltas" asi acabaron en el lote de 677 huerfanas.

    Por eso permitir_huerfanas viene a false: las que el catalogo da a 0 se
    saltan y se devuelven en huerfanas_evitadas. Para esas la herramienta es
    /api/v1/marketplace/reconciliar-espejo, que SIEMBRA la fila con la
    cantidad real en vez de borrarla, y entonces el delta si puede apagarla.

    Borrar la fila solo es correcto cuando el catalogo tiene stock > 0: ahi
    el SKU vuelve a entrar como alta nueva y se reenvia.
    """
    import db
    import re as _re

    if marketplace not in ("cdl", "fnac", "ambos"):
        return JSONResponse(status_code=400, content={
            "status": "error", "message": "marketplace: cdl | fnac | ambos"})

    crudos = payload.get("skus") or []
    if not isinstance(crudos, list):
        return JSONResponse(status_code=400, content={
            "status": "error", "message": "skus debe ser una lista"})
    if len(crudos) > 5000:
        return JSONResponse(status_code=400, content={
            "status": "error",
            "message": f"Maximo 5000 por llamada, llegaron {len(crudos)}"})

    vistos, skus = set(), []
    for c in crudos:
        e = _re.sub(r"[^0-9A-Za-z]", "", str(c or "").upper().replace("KALAMO-", ""))
        if e and e not in vistos:
            vistos.add(e)
            skus.append(e)
    if not skus:
        return JSONResponse(status_code=400, content={
            "status": "error", "message": "Ninguna SKU utilizable"})

    tablas = {"cdl": ["mirakl_offer_state"], "fnac": ["fnac_offer_state"],
              "ambos": ["mirakl_offer_state", "fnac_offer_state"]}[marketplace]

    conn = db.get_connection()
    cur = conn.cursor()
    resultado = {}
    try:
        descartados = []
        if saltar_rechazados:
            db.execute_query(cur, """
                SELECT sku FROM cdl_sku_rechazado WHERE sku = ANY(?)
            """, (skus,))
            descartados = [r[0] for r in cur.fetchall()]
            if descartados:
                fuera = set(descartados)
                skus = [s for s in skus if s not in fuera]

        huerfanas_evitadas = []
        if not permitir_huerfanas and skus:
            db.execute_query(cur, """
                SELECT c.isbn FROM catalogo_publicable c
                WHERE c.isbn = ANY(?) AND c.stock <= 0
            """, (skus,))
            huerfanas_evitadas = [r[0] for r in cur.fetchall()]
            if huerfanas_evitadas:
                fuera = set(huerfanas_evitadas)
                skus = [s2 for s2 in skus if s2 not in fuera]

        for tabla in tablas:
            if not skus:
                resultado[tabla] = {"presentes": 0, "borrados": 0}
                continue
            db.execute_query(cur, f"""
                SELECT count(*) FROM {tabla} WHERE sku = ANY(?)
            """, (skus,))
            presentes = int(cur.fetchone()[0] or 0)
            borrados = 0
            if not dry_run and presentes:
                db.execute_query(cur, f"""
                    DELETE FROM {tabla} WHERE sku = ANY(?)
                """, (skus,))
                borrados = cur.rowcount or 0
            resultado[tabla] = {"presentes": presentes, "borrados": borrados}
        if not dry_run:
            conn.commit()
    except Exception as e:
        conn.rollback()
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:200]})
    finally:
        conn.close()

    if not dry_run:
        try:
            import audit_log
            audit_log.log_event(
                "marketplace", "olvidar_envio",
                f"{sum(v['borrados'] for v in resultado.values())} filas de estado "
                f"borradas en {marketplace}",
                detalle={"marketplace": marketplace, "skus": len(skus),
                         "descartados": len(descartados), "tablas": resultado})
        except Exception:
            pass

    return JSONResponse(content={
        "status": "ok",
        "dry_run": dry_run,
        "marketplace": marketplace,
        "recibidos": len(crudos),
        "utilizables": len(skus),
        "descartados_por_rechazados": len(descartados),
        "huerfanas_evitadas": len(huerfanas_evitadas),
        "tablas": resultado,
        "nota": ("Nada borrado, dry_run=true." if dry_run else
                 "El delta los reenviara en su proxima vuelta con el valor "
                 "que tenga el catalogo en ese momento."),
        "aviso": (f"{len(huerfanas_evitadas)} SKU estan a 0 en catalogo: "
                  "borrarles la fila los dejaria inalcanzables. Para apagarlos "
                  "usa /api/v1/marketplace/reconciliar-espejo."
                  if huerfanas_evitadas else None),
    })


@app.get("/api/v1/audit/brecha-precio", tags=["Auditoria"])
async def audit_brecha_precio(
    umbral: float = Query(0.30, ge=0.05, le=0.95),
    limite: int = Query(2000, ge=1, le=20000),
):
    """
    Libros cuyo proveedor real cobra mucho menos que el precio publicado.

    El precio sale del PVP mas alto de los proveedores con stock y el envio
    del mas barato, que es lo acordado con operaciones el 29/09/2026: se
    compra al barato y se vende al PVP mas alto del mercado. Pero cuando la
    distancia entre los dos se dispara, la diferencia deja de ser margen y
    pasa a ser dato mal cargado: el peor caso medido eran 260,00 EUR de
    precio publicado frente a 19,23 del proveedor que sirve.

    Ademas, si el libro tiene precio fijo, cobrar muy por encima del PVP real
    es un problema legal, no solo comercial. Por eso estos no se ofertan
    hasta revisarlos: catalogo_publicable les pone stock 0.

    Esta es la lista para revisarlos.
    """
    import db
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        db.execute_query(cur, """
            SELECT c.isbn, c.titulo, c.proveedor, c.precio_coste,
                   c.precio_odoo, c.precio_marketplace, c.stock
            FROM catalogo_publicable c
            WHERE c.precio_coste > 0 AND c.precio_odoo > 0
              AND (c.precio_odoo - c.precio_coste) / c.precio_odoo > ?
            ORDER BY (c.precio_odoo - c.precio_coste) / c.precio_odoo DESC
            LIMIT ?
        """, (umbral, limite))
        filas = cur.fetchall()
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:200]})
    finally:
        conn.close()

    libros = []
    for r in filas:
        coste = float(r[3]) if r[3] is not None else None
        pub = float(r[4]) if r[4] is not None else None
        libros.append({
            "isbn": r[0], "titulo": r[1], "proveedor_que_sirve": r[2],
            "pvp_del_que_sirve": coste, "precio_publicado": pub,
            "brecha_pct": round((pub - coste) / pub * 100, 1) if pub else None,
            "diferencia_eur": round(pub - coste, 2) if (pub and coste) else None,
            "stock": r[6],
        })
    return JSONResponse(content={
        "status": "ok", "umbral_pct": round(umbral * 100, 1),
        "total": len(libros), "libros": libros,
        "nota": "Con stock 0 hasta que se revisen. Ver BRECHA_MAX en catalogo_publicable.py.",
    })


@app.post("/api/v1/odoo/mirror/refrescar-precios", tags=["Odoo"])
async def mirror_refrescar_precios(
    payload: dict = Body(default={}),
    dry_run: bool = Query(True, description="True = solo contar, sin escribir"),
    tolerancia: float = Query(0.005, ge=0, le=5,
                              description="Diferencia en euros que se ignora"),
    origen: str = Query("odoo", description="odoo | proveedor"),
    solo_subidas: bool = Query(
        False, description="Solo aplicar donde el precio sube (origen=proveedor)"),
):
    """
    Pone en odoo_books_mirror.list_price el precio que Odoo tiene AHORA.

    Por que hace falta. catalogo_publicable.precio_odoo -y por tanto el precio
    que sale a los marketplaces- se lee de odoo_books_mirror.list_price. Ese
    campo NO se sincroniza solo: lo escribe auto_scrape al crear el libro, con
    el PVP mas alto de los proveedores que hubiera en ese momento, y lo unico
    que lo refrescaria desde Odoo es run_mirror_job, que es manual y ademas se
    atasca en el many2many de public_categ_ids.

    Resultado: el precio se congela el dia del alta. Medido el 28/09/2026:
    9.012 libros publicados por debajo de Odoo, 243 a menos de la mitad y 100
    a menos de la cuarta parte. Un ejemplo: Odoo 10,58 y la copia 3,00, que
    era lo que costaba el dia que se creo la ficha.

    Esto es el parche. El arreglo de fondo es que catalogo_publicable calcule
    el precio del proveedor que el mismo elige -ya lo guarda en precio_coste-
    en vez de leerlo del espejo, y entonces la deriva no puede ocurrir.

    Sin odoo_ids en el cuerpo recorre TODO el espejo por lotes. Con odoo_ids
    mira solo esos. dry_run=true por defecto: devuelve cuantos cambiarian y
    una muestra, sin tocar nada.
    """
    import db
    from odoo_client import OdooClient

    if origen not in ("odoo", "proveedor"):
        return JSONResponse(status_code=400, content={
            "status": "error", "message": "origen: odoo | proveedor"})

    ids_pedidos = payload.get("odoo_ids") if isinstance(payload, dict) else None
    if ids_pedidos is not None:
        if not isinstance(ids_pedidos, list) or not ids_pedidos:
            return JSONResponse(status_code=400, content={
                "status": "error", "message": "odoo_ids debe ser una lista no vacia"})
        if len(ids_pedidos) > 50000:
            return JSONResponse(status_code=400, content={
                "status": "error",
                "message": f"Maximo 50000 por llamada, llegaron {len(ids_pedidos)}"})
        try:
            ids_pedidos = [int(x) for x in ids_pedidos]
        except Exception:
            return JSONResponse(status_code=400, content={
                "status": "error", "message": "odoo_ids deben ser enteros"})

    # origen=proveedor: el valor bueno no esta ni en el espejo ni en Odoo, se
    # calcula. catalogo_publicable.precio_coste ES el PVP del proveedor que la
    # propia tabla elige -el mas barato con almacen, no pausado y con stock-,
    # asi que web_price(precio_coste) es lo que deberia haber en list_price.
    # Verificado a mano el 29/09/2026 sobre ocho libros de los dos tipos: los
    # de proveedor unico, donde Odoo acertaba, y los de varios proveedores,
    # donde acertaba el espejo. En los ocho da el valor correcto.
    if origen == "proveedor":
        import pricing_engine
        conn = db.get_connection()
        cur = conn.cursor()
        revisados = distintos = actualizados = sin_precio = 0
        suben = bajan = omitidos_por_bajar = 0
        euros_suben = euros_bajan = 0.0
        mayor_subida = mayor_bajada = None
        # Tramos de bajada: no es lo mismo perder un 3% que la mitad. Un 3% es
        # el mismo libro un poco mas barato en otro proveedor; un 30% suele ser
        # un precio mal cargado. Sin esto la cifra global no deja decidir.
        tramos = {"<5%": [0, 0.0], "5-15%": [0, 0.0],
                  "15-30%": [0, 0.0], ">30%": [0, 0.0]}
        muestra: list[dict] = []
        errores: list[str] = []
        try:
            if ids_pedidos:
                db.execute_query(cur, """
                    SELECT m.odoo_id, m.list_price, c.precio_coste, c.proveedor
                    FROM odoo_books_mirror m
                    JOIN catalogo_publicable c ON c.isbn = m.barcode
                    WHERE m.odoo_id = ANY(?)
                """, (ids_pedidos,))
            else:
                db.execute_query(cur, """
                    SELECT m.odoo_id, m.list_price, c.precio_coste, c.proveedor
                    FROM odoo_books_mirror m
                    JOIN catalogo_publicable c ON c.isbn = m.barcode
                    WHERE c.stock > 0
                """)
            filas = cur.fetchall()
            cambios: list[tuple] = []
            for oid, viejo, coste, prov in filas:
                revisados += 1
                if coste is None or float(coste) <= 0:
                    sin_precio += 1
                    continue
                nuevo = pricing_engine.web_price(float(coste))
                if nuevo is None:
                    sin_precio += 1
                    continue
                nuevo = round(float(nuevo), 2)
                v = float(viejo) if viejo is not None else None
                if v is not None and abs(v - nuevo) <= tolerancia:
                    continue
                distintos += 1
                # El reparto importa mas que el total: subir acerca el precio al
                # PVP real del proveedor y recupera margen; bajar lo aleja y es
                # la direccion que hace dano. En septiembre una corrida iba a
                # tirar 89.936 precios y se caza justo mirando esto.
                dif = (nuevo - v) if v is not None else None
                fila = {"odoo_id": int(oid), "espejo": v, "correcto": nuevo,
                        "diferencia": round(dif, 2) if dif is not None else None,
                        "pvp_proveedor": float(coste), "proveedor": prov}
                if dif is not None and dif < 0:
                    bajan += 1
                    euros_bajan += -dif
                    pct = (-dif / v * 100.0) if v else 0.0
                    k = ("<5%" if pct < 5 else "5-15%" if pct < 15
                         else "15-30%" if pct < 30 else ">30%")
                    tramos[k][0] += 1
                    tramos[k][1] += -dif
                    if mayor_bajada is None or dif < mayor_bajada["diferencia"]:
                        mayor_bajada = fila
                    if solo_subidas:
                        omitidos_por_bajar += 1
                        continue
                elif dif is not None:
                    suben += 1
                    euros_suben += dif
                    if mayor_subida is None or dif > mayor_subida["diferencia"]:
                        mayor_subida = fila
                if len(muestra) < 15:
                    muestra.append(fila)
                cambios.append((nuevo, int(oid)))

            if cambios and not dry_run:
                from psycopg2.extras import execute_values
                for i in range(0, len(cambios), 5000):
                    execute_values(cur, """
                        UPDATE odoo_books_mirror AS m
                        SET list_price = v.precio, synced_at = NOW()
                        FROM (VALUES %s) AS v(precio, odoo_id)
                        WHERE m.odoo_id = v.odoo_id
                    """, cambios[i:i + 5000], template="(%s::numeric,%s::bigint)")
                    conn.commit()
                    actualizados += len(cambios[i:i + 5000])
        except Exception as e:
            conn.rollback()
            errores.append(f"{type(e).__name__}: {e}"[:200])
        finally:
            conn.close()

        if not dry_run and actualizados:
            try:
                import audit_log
                audit_log.log_event(
                    "odoo", "refrescar_precios_espejo_desde_proveedor",
                    f"{actualizados} precios recalculados desde el proveedor elegido",
                    detalle={"revisados": revisados, "distintos": distintos,
                             "actualizados": actualizados, "muestra": muestra[:5]})
            except Exception:
                pass

        return JSONResponse(content={
            "status": "ok" if not errores else "ok_con_errores",
            "dry_run": dry_run, "origen": "proveedor",
            "alcance": f"{len(ids_pedidos)} odoo_id" if ids_pedidos else "catalogo con stock",
            "revisados": revisados, "distintos_del_espejo": distintos,
            "actualizados": actualizados, "sin_precio_utilizable": sin_precio,
            "solo_subidas": solo_subidas,
            "reparto": {
                "suben": suben, "bajan": bajan,
                "euros_que_suben": round(euros_suben, 2),
                "euros_que_bajan": round(euros_bajan, 2),
                "omitidos_por_bajar": omitidos_por_bajar,
                "bajadas_por_tramo": {k: {"libros": v[0], "euros": round(v[1], 2)}
                                      for k, v in tramos.items()},
                "mayor_subida": mayor_subida, "mayor_bajada": mayor_bajada,
            },
            "muestra": muestra, "errores": errores[:5],
            "nota": ("Nada escrito, dry_run=true." if dry_run else
                     "El catalogo los recoge en su proxima vuelta y los feeds "
                     "reenvian lo que cambie."),
        })

    conn = db.get_connection()
    cur = conn.cursor()
    try:
        if ids_pedidos:
            db.execute_query(cur, """
                SELECT odoo_id, list_price FROM odoo_books_mirror
                WHERE odoo_id = ANY(?)
            """, (ids_pedidos,))
        else:
            db.execute_query(cur, """
                SELECT odoo_id, list_price FROM odoo_books_mirror
                WHERE odoo_id IS NOT NULL
            """)
        actuales = {int(r[0]): (float(r[1]) if r[1] is not None else None)
                    for r in cur.fetchall()}
    except Exception as e:
        conn.close()
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:200]})

    ids = sorted(actuales.keys())
    revisados = 0
    distintos = 0
    actualizados = 0
    sin_precio_en_odoo = 0
    no_estan_en_odoo = 0
    muestra: list[dict] = []
    errores: list[str] = []

    try:
        async with OdooClient() as odoo:
            for i in range(0, len(ids), 500):
                trozo = ids[i:i + 500]
                try:
                    filas = await odoo.read("product.product", trozo, ["list_price"])
                except Exception as e:
                    errores.append(f"lote {i}: {type(e).__name__}: {e}"[:160])
                    continue

                vistos = set()
                cambios: list[tuple] = []
                for f in filas or []:
                    oid = int(f.get("id") or 0)
                    if not oid:
                        continue
                    vistos.add(oid)
                    revisados += 1
                    nuevo = f.get("list_price")
                    if nuevo is None:
                        sin_precio_en_odoo += 1
                        continue
                    nuevo = round(float(nuevo), 2)
                    viejo = actuales.get(oid)
                    if viejo is not None and abs(viejo - nuevo) <= tolerancia:
                        continue
                    distintos += 1
                    if len(muestra) < 15:
                        muestra.append({"odoo_id": oid, "espejo": viejo, "odoo": nuevo})
                    cambios.append((nuevo, oid))
                no_estan_en_odoo += len(trozo) - len(vistos)

                if cambios and not dry_run:
                    try:
                        from psycopg2.extras import execute_values
                        execute_values(cur, """
                            UPDATE odoo_books_mirror AS m
                            SET list_price = v.precio, synced_at = NOW()
                            FROM (VALUES %s) AS v(precio, odoo_id)
                            WHERE m.odoo_id = v.odoo_id
                        """, cambios, template="(%s::numeric,%s::bigint)")
                        conn.commit()
                        actualizados += len(cambios)
                    except Exception as e:
                        conn.rollback()
                        errores.append(f"update lote {i}: {type(e).__name__}: {e}"[:160])
    except Exception as e:
        errores.append(f"odoo: {type(e).__name__}: {e}"[:200])
    finally:
        conn.close()

    if not dry_run and actualizados:
        try:
            import audit_log
            audit_log.log_event(
                "odoo", "refrescar_precios_espejo",
                f"{actualizados} precios del espejo puestos al dia desde Odoo",
                detalle={"revisados": revisados, "distintos": distintos,
                         "actualizados": actualizados, "muestra": muestra[:5]})
        except Exception:
            pass

    return JSONResponse(content={
        "status": "ok" if not errores else "ok_con_errores",
        "dry_run": dry_run,
        "alcance": f"{len(ids)} odoo_id" + (" (los pedidos)" if ids_pedidos else " (todo el espejo)"),
        "revisados": revisados,
        "distintos_de_odoo": distintos,
        "actualizados": actualizados,
        "sin_precio_en_odoo": sin_precio_en_odoo,
        "no_estan_en_odoo": no_estan_en_odoo,
        "muestra": muestra,
        "errores": errores[:5],
        "nota": ("Nada escrito, dry_run=true." if dry_run else
                 "El catalogo los recoge en su proxima regeneracion (cron 1h) "
                 "y los feeds los reenvian porque el precio cambia."),
    })


@app.post("/api/v1/marketplace/reconciliar-espejo", tags=["Marketplace"])
async def marketplace_reconciliar_espejo(
    marketplace: str = Query("cdl", description="cdl | fnac"),
    dry_run: bool = Query(True, description="True = solo contar, sin escribir"),
    solo_huerfanas: bool = Query(
        True, description="True = solo sembrar las que no tienen fila; False = reconciliar todo"),
    ventana_horas: int = Query(24, ge=1, le=720),
):
    """
    Pone en la tabla de estado lo que el marketplace dice tener DE VERDAD,
    tomandolo del barrido.

    Por que hace falta. mirakl_offer_state / fnac_offer_state significan hoy
    "lo que creemos haber mandado", y eso es justo lo que mintio cuando CdL
    cerro la tienda: el espejo decia 330.000 ofertas vivas mientras estaban
    todas inactivas. Con esto pasan a significar "lo ultimo que sabemos que
    el marketplace tiene", que es lo que habria cazado el cierre el mismo dia.

    Y cierra un agujero de diseno. El WHERE del feed es:

        (m.sku IS NULL AND f.cantidad > 0)                  -- alta nueva
        OR (m.sku IS NOT NULL AND m.last_quantity <> ...)   -- cambio

    Una oferta viva en el marketplace, a 0 en catalogo y SIN fila en el
    espejo no cumple ninguna de las dos: el alta exige cantidad > 0 y el
    apagado exige que la fila exista. Es inalcanzable por diseno, y no solo
    para un lote concreto: le pasa a cualquier oferta publicada por una via
    que no escribiera en el espejo -el pipeline viejo, por ejemplo-. Al
    sembrar la fila con la cantidad real, el delta ve catalogo 0 contra
    espejo N y la apaga con la maquinaria de siempre.

    solo_huerfanas=true es la siembra: solo crea filas que faltan, no toca
    ninguna existente. En false reconcilia todo, y entonces vale la cautela
    de no pisar un envio mas reciente que la observacion del barrido.
    """
    import db

    if marketplace not in ("cdl", "fnac"):
        return JSONResponse(status_code=400, content={
            "status": "error", "message": "marketplace: cdl | fnac"})

    barrido, estado = {
        "cdl": ("cdl_barrido", "mirakl_offer_state"),
        "fnac": ("fnac_barrido", "fnac_offer_state"),
    }[marketplace]

    # Una fila por EAN: la observacion mas reciente de la ventana.
    ultima = f"""
        SELECT DISTINCT ON (b.ean) b.ean, b.cantidad, b.precio, b.scanned_at
        FROM {barrido} b
        WHERE b.scanned_at > (SELECT max(scanned_at) FROM {barrido})
                             - INTERVAL '{int(ventana_horas)} hours'
          AND b.ean IS NOT NULL
        ORDER BY b.ean, b.scanned_at DESC
    """

    conn = db.get_connection()
    cur = conn.cursor()
    try:
        db.execute_query(cur, f"""
            WITH v AS ({ultima})
            SELECT count(*) AS observadas,
                   count(*) FILTER (WHERE NOT EXISTS (
                       SELECT 1 FROM {estado} m WHERE m.sku = v.ean)) AS sin_fila,
                   count(*) FILTER (WHERE v.cantidad > 0 AND NOT EXISTS (
                       SELECT 1 FROM {estado} m WHERE m.sku = v.ean)
                     AND NOT EXISTS (SELECT 1 FROM catalogo_publicable c
                                     WHERE c.isbn = v.ean AND c.stock > 0)) AS huerfanas,
                   COALESCE(sum(v.cantidad) FILTER (WHERE v.cantidad > 0 AND NOT EXISTS (
                       SELECT 1 FROM {estado} m WHERE m.sku = v.ean)
                     AND NOT EXISTS (SELECT 1 FROM catalogo_publicable c
                                     WHERE c.isbn = v.ean AND c.stock > 0)), 0) AS uds_huerfanas
            FROM v
        """)
        r = cur.fetchone()
        antes = {"observadas": int(r[0] or 0), "sin_fila": int(r[1] or 0),
                 "huerfanas": int(r[2] or 0), "uds_huerfanas": int(r[3] or 0)}

        escritas = 0
        if not dry_run:
            if solo_huerfanas:
                # Solo las vivas alli que el catalogo da por agotadas y que el
                # espejo no conoce. No toca ninguna fila existente.
                db.execute_query(cur, f"""
                    WITH v AS ({ultima})
                    INSERT INTO {estado} (sku, last_quantity, last_price, last_pushed_at)
                    SELECT v.ean, v.cantidad, v.precio, v.scanned_at
                    FROM v
                    WHERE v.cantidad > 0
                      AND NOT EXISTS (SELECT 1 FROM {estado} m WHERE m.sku = v.ean)
                      AND NOT EXISTS (SELECT 1 FROM catalogo_publicable c
                                      WHERE c.isbn = v.ean AND c.stock > 0)
                    ON CONFLICT (sku) DO NOTHING
                """)
            else:
                # Reconciliacion completa. El WHERE del DO UPDATE es la cautela:
                # si el feed empujo DESPUES de que el barrido mirara, manda el
                # envio, no la observacion vieja.
                db.execute_query(cur, f"""
                    WITH v AS ({ultima})
                    INSERT INTO {estado} (sku, last_quantity, last_price, last_pushed_at)
                    SELECT v.ean, v.cantidad, v.precio, v.scanned_at
                    FROM v
                    ON CONFLICT (sku) DO UPDATE SET
                        last_quantity = EXCLUDED.last_quantity,
                        last_price = EXCLUDED.last_price,
                        last_pushed_at = EXCLUDED.last_pushed_at
                    WHERE {estado}.last_pushed_at IS NULL
                       OR {estado}.last_pushed_at < EXCLUDED.last_pushed_at
                """)
            escritas = cur.rowcount or 0
            conn.commit()
    except Exception as e:
        conn.rollback()
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"{type(e).__name__}: {e}"[:200]})
    finally:
        conn.close()

    if not dry_run:
        try:
            import audit_log
            audit_log.log_event(
                "marketplace", "reconciliar_espejo",
                f"{escritas} filas de estado escritas en {marketplace}",
                detalle={"marketplace": marketplace, "solo_huerfanas": solo_huerfanas,
                         "ventana_horas": ventana_horas, "escritas": escritas,
                         "antes": antes})
        except Exception:
            pass

    return JSONResponse(content={
        "status": "ok",
        "dry_run": dry_run,
        "marketplace": marketplace,
        "modo": "siembra de huerfanas" if solo_huerfanas else "reconciliacion completa",
        "ventana_horas": ventana_horas,
        "antes": antes,
        "filas_escritas": escritas,
        "nota": ("Nada escrito, dry_run=true." if dry_run else
                 "El delta vera catalogo 0 contra espejo N y las apagara en su "
                 "proxima vuelta."),
    })


@app.get("/api/v1/audit/libros-fallidos", tags=["Auditoria"])
async def audit_libros_fallidos(limite: int = Query(100, ge=1, le=1000),
                                solo_abiertos: bool = Query(True)):
    """
    Libros que se vendieron sin estar, con el stock que el proveedor
    declaraba al fallar. Un abierto no se oferta hasta que el proveedor
    CAMBIE ese numero: reafirmarlo no cuenta como informacion nueva.
    """
    import db
    import catalogo_publicable as cp
    cp.ensure_schema()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        filtro = "WHERE f.resuelto_en IS NULL" if solo_abiertos else ""
        db.execute_query(cur, f"""
            SELECT f.isbn, f.proveedor_email, f.stock_declarado, f.veces,
                   f.detectado_en, f.resuelto_en, m.name,
                   lp.stock_disponible
            FROM {cp.TABLA_FALLIDOS} f
            LEFT JOIN odoo_books_mirror m ON m.barcode = f.isbn
            LEFT JOIN libros_proveedor lp ON lp.isbn = f.isbn
                 AND lp.proveedor_email = f.proveedor_email
            {filtro}
            ORDER BY f.veces DESC, f.detectado_en DESC
            LIMIT {int(limite)}
        """)
        cols = [c[0] for c in cur.description]
        libros = [dict(zip(cols, r)) for r in cur.fetchall()]
        db.execute_query(cur, f"""
            SELECT COUNT(*) FILTER (WHERE resuelto_en IS NULL),
                   COUNT(*) FILTER (WHERE resuelto_en IS NOT NULL)
            FROM {cp.TABLA_FALLIDOS}
        """)
        abiertos, resueltos = cur.fetchone()
    finally:
        conn.close()
    return JSONResponse(content=jsonable_encoder(
        {"abiertos": abiertos, "resueltos": resueltos, "libros": libros}))


@app.get("/api/v1/admin/odoo-warehouses", tags=["Admin"])
async def admin_odoo_warehouses():
    """
    Lista los warehouses de Odoo con su code y lot_stock_id. Util para que
    el sync SINLI verifique que sus codigos (AZE01, ICA01, LES01...) coinciden
    con los reales antes de escribir stock.quant.
    """
    from odoo_client import OdooClient
    try:
        async with OdooClient() as odoo:
            rows = await odoo.search_read(
                "stock.warehouse",
                [],
                ["id", "code", "name", "lot_stock_id"],
                order="code",
            )
        out = []
        for r in rows:
            lot = r.get("lot_stock_id")
            lot_id = lot[0] if isinstance(lot, list) and lot else None
            lot_name = lot[1] if isinstance(lot, list) and len(lot) > 1 else None
            out.append({
                "id": r.get("id"),
                "code": r.get("code") or "",
                "name": r.get("name") or "",
                "lot_stock_id": lot_id,
                "lot_stock_name": lot_name,
            })
        return JSONResponse(content={"warehouses": out, "count": len(out)})
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "error": f"{type(e).__name__}: {e}"
        })


@app.get("/api/v1/admin/odoo-modules", tags=["Admin"])
async def admin_odoo_modules():
    """
    Comprueba si modulos clave estan instalados en Odoo. Necesario para
    decidir si push de categorias va a `categ_id` (interna, siempre existe)
    o a `public_categ_ids` (e-commerce, requiere website_sale).
    """
    from odoo_client import OdooClient
    interesting = ["website_sale", "website", "stock", "sale", "purchase",
                   "product", "account"]
    try:
        async with OdooClient() as odoo:
            rows = await odoo.search_read(
                "ir.module.module",
                [["name", "in", interesting]],
                ["name", "state"],
            )
        installed = {r["name"]: r["state"] for r in rows}
        return JSONResponse(content={
            "modules": installed,
            "website_sale_installed": installed.get("website_sale") == "installed",
            "interpretation": (
                "website_sale instalado -> usar public_categ_ids para Shopify"
                if installed.get("website_sale") == "installed"
                else "website_sale NO instalado -> solo categ_id por ahora"
            ),
        })
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "error": f"{type(e).__name__}: {e}"
        })


@app.get("/api/v1/admin/throughput", tags=["Admin"])
async def admin_throughput():
    """
    Medidor HONESTO de velocidad basado en cdl_fetched_at / gbooks_fetched_at
    persistido en la BD. A diferencia de los counters del job (que se
    resetean con cada redeploy), esto cuenta filas reales con timestamp
    en los ultimos N minutos. Si lleva dias sin cambiar, hay un problema.
    """
    import db as dbmod
    out = {"windows": {}}
    conn = dbmod.get_connection()
    cur = conn.cursor()
    for minutes in (15, 60, 240, 1440):  # 15min, 1h, 4h, 24h
        ranges = {}
        try:
            dbmod.execute_query(cur,
                f"SELECT COUNT(*) FROM odoo_books_mirror "
                f"WHERE cdl_fetched_at >= NOW() - INTERVAL '{minutes} minutes'")
            ranges["cdl_fetched"] = cur.fetchone()[0]
        except Exception:
            try: conn.rollback()
            except Exception: pass
            ranges["cdl_fetched"] = None
        try:
            dbmod.execute_query(cur,
                f"SELECT COUNT(*) FROM odoo_books_mirror "
                f"WHERE gbooks_fetched_at >= NOW() - INTERVAL '{minutes} minutes'")
            ranges["gbooks_fetched"] = cur.fetchone()[0]
        except Exception:
            try: conn.rollback()
            except Exception: pass
            ranges["gbooks_fetched"] = None
        if ranges["cdl_fetched"]:
            ranges["cdl_per_min"] = round(ranges["cdl_fetched"] / minutes, 2)
        else:
            ranges["cdl_per_min"] = 0
        if ranges["gbooks_fetched"]:
            ranges["gbooks_per_min"] = round(ranges["gbooks_fetched"] / minutes, 2)
        else:
            ranges["gbooks_per_min"] = 0
        out["windows"][f"{minutes}min"] = ranges
    conn.close()
    return JSONResponse(content=out)


@app.get("/api/v1/admin/diagnose", tags=["Admin"])
async def admin_diagnose():
    """
    Diagnostico completo: shard config + counts reales por filtro.
    Util cuando "Target: 0" — te dice exactamente por que no encuentra libros.
    """
    import db as dbmod
    import odoo_mirror as om
    conn = dbmod.get_connection()
    cur = conn.cursor()
    out = {
        "shard": {
            "index": om.WORKER_SHARD_INDEX,
            "count": om.WORKER_SHARD_COUNT,
            "clause": om._shard_clause(),
        },
        "counts": {},
        "errors": [],
    }
    queries = [
        ("total_mirror", "SELECT COUNT(*) FROM odoo_books_mirror"),
        ("total_mirror_shard",
            f"SELECT COUNT(*) FROM odoo_books_mirror WHERE {om._shard_clause()}"),
        ("with_barcode_shard",
            f"SELECT COUNT(*) FROM odoo_books_mirror WHERE barcode IS NOT NULL AND barcode <> '' AND {om._shard_clause()}"),
        ("without_categ_shard",
            f"SELECT COUNT(*) FROM odoo_books_mirror "
            f"WHERE barcode IS NOT NULL AND barcode <> '' "
            f"AND (inferred_categories IS NULL OR inferred_categories = '') "
            f"AND {om._shard_clause()}"),
        ("not_cdl_fetched_shard",
            f"SELECT COUNT(*) FROM odoo_books_mirror "
            f"WHERE barcode IS NOT NULL AND barcode <> '' "
            f"AND cdl_fetched_at IS NULL "
            f"AND {om._shard_clause()}"),
        ("cdl_search_target_shard",
            f"SELECT COUNT(*) FROM odoo_books_mirror "
            f"WHERE barcode IS NOT NULL AND barcode <> '' "
            f"AND (inferred_categories IS NULL OR inferred_categories = '') "
            f"AND cdl_fetched_at IS NULL "
            f"AND {om._shard_clause()}"),
        ("cdl_sitemap_target_shard",
            f"SELECT COUNT(*) FROM odoo_books_mirror m "
            f"INNER JOIN cdl_isbn_index ci ON m.barcode = ci.isbn "
            f"WHERE m.barcode IS NOT NULL AND m.barcode <> '' "
            f"AND (m.inferred_categories IS NULL OR m.inferred_categories = '') "
            f"AND m.cdl_fetched_at IS NULL "
            f"AND {om._shard_clause('m.odoo_id')}"),
        ("gbooks_target_shard",
            f"SELECT COUNT(*) FROM odoo_books_mirror "
            f"WHERE barcode IS NOT NULL AND barcode <> '' "
            f"AND gbooks_fetched_at IS NULL "
            f"AND {om._shard_clause()}"),
        ("isbn_index_total", "SELECT COUNT(*) FROM cdl_isbn_index"),
        # ── Proveedores espejados desde Odoo (product.supplierinfo) ──
        ("with_supplier_odoo",
            "SELECT COUNT(*) FROM odoo_books_mirror "
            "WHERE supplier_count IS NOT NULL AND supplier_count > 0"),
        # ── Stats de precios desde Odoo (list_price) ──
        # CAST a FLOAT obligatorio: psycopg2 devuelve Decimal y JSONResponse
        # no sabe serializarlo -> 500 'Internal Server Error'.
        ("price_from_odoo_any",
            "SELECT COUNT(*) FROM odoo_books_mirror WHERE list_price IS NOT NULL"),
        ("price_from_odoo_nonzero",
            "SELECT COUNT(*) FROM odoo_books_mirror WHERE list_price > 0"),
        ("price_avg_odoo",
            "SELECT CAST(ROUND(AVG(list_price)::numeric, 2) AS FLOAT) FROM odoo_books_mirror WHERE list_price > 0"),
        ("price_min_odoo",
            "SELECT CAST(MIN(list_price) AS FLOAT) FROM odoo_books_mirror WHERE list_price > 0"),
        ("price_max_odoo",
            "SELECT CAST(MAX(list_price) AS FLOAT) FROM odoo_books_mirror WHERE list_price > 0"),
    ]
    from decimal import Decimal
    for key, q in queries:
        try:
            dbmod.execute_query(cur, q)
            v = cur.fetchone()[0]
            # Decimal -> float para que JSONResponse pueda serializar
            if isinstance(v, Decimal):
                v = float(v)
            out["counts"][key] = v
        except Exception as e:
            out["counts"][key] = None
            out["errors"].append(f"{key}: {type(e).__name__}: {str(e)[:200]}")
            try: conn.rollback()
            except Exception: pass
    conn.close()
    return JSONResponse(content=out)


@app.post("/api/v1/admin/run-migrations", tags=["Admin"])
async def admin_run_migrations():
    """
    Re-ejecuta init_db() para aplicar todos los ALTER TABLE / CREATE TABLE
    pendientes. Idempotente — si ya estan aplicados, no hace nada. Sin
    redeploy. Devuelve la lista de columnas resultante de odoo_books_mirror.
    """
    from scraper import init_db
    import db as dbmod
    try:
        init_db()
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "error": f"init_db() FAILED: {type(e).__name__}: {e}"
        })

    # Verificar que las columnas criticas existen
    conn = dbmod.get_connection()
    cur = conn.cursor()
    try:
        if dbmod.IS_POSTGRES:
            dbmod.execute_query(cur, """
                SELECT column_name FROM information_schema.columns
                WHERE table_name = 'odoo_books_mirror'
                ORDER BY ordinal_position
            """)
            cols = [r[0] for r in cur.fetchall()]
        else:
            cur.execute("PRAGMA table_info(odoo_books_mirror)")
            cols = [r[1] for r in cur.fetchall()]
        expected_cdl = [
            "cdl_author", "cdl_editorial", "cdl_image_url",
            "cdl_weight", "cdl_height", "cdl_width", "cdl_binding",
            "cdl_translator", "cdl_illustrator", "cdl_collection",
            "cdl_pages", "cdl_release_date", "cdl_url", "cdl_price",
            "cdl_language",
        ]
        missing = [c for c in expected_cdl if c not in cols]
        return JSONResponse(content={
            "status": "ok",
            "total_columns": len(cols),
            "cdl_columns_missing": missing,
            "cdl_columns_present": [c for c in expected_cdl if c in cols],
            "columns": cols,
        })
    finally:
        conn.close()


@app.get("/api/v1/odoo/mirror/browse", tags=["Odoo"])
async def odoo_mirror_browse(
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=10, le=200),
    search: str = Query(""),
    has_category: str = Query("any"),
    has_description: str = Query("any"),
    has_supplier: str = Query("any"),
    has_image: str = Query("any"),
    supplier: str = Query(""),
):
    """
    Lista paginada del mirror con filtros utiles para auditar el progreso
    del enriquecimiento. Para detalle de un libro -> /odoo/mirror/book/{id}.
    """
    import db as dbmod
    where = ["1=1"]
    params = []

    if search.strip():
        s = f"%{search.strip()}%"
        where.append("(m.barcode ILIKE ? OR m.name ILIKE ? OR m.cdl_author ILIKE ?)")
        params.extend([s, s, s])

    def _flag(col, mode):
        if mode == "yes":
            where.append(f"({col} IS NOT NULL AND {col} <> '')")
        elif mode == "no":
            where.append(f"({col} IS NULL OR {col} = '')")

    _flag("m.inferred_categories", has_category)
    _flag("m.description", has_description)
    _flag("m.supplier_names", has_supplier)
    _flag("COALESCE(m.cdl_image_url, m.gbooks_thumbnail)", has_image)

    if supplier.strip():
        where.append("m.supplier_names ILIKE ?")
        params.append(f"%{supplier.strip()}%")

    where_sql = " AND ".join(where)
    offset = (page - 1) * per_page

    conn = dbmod.get_connection()
    cur = conn.cursor()
    try:
        dbmod.execute_query(cur, f"SELECT COUNT(*) FROM odoo_books_mirror m WHERE {where_sql}", tuple(params))
        total = cur.fetchone()[0]

        dbmod.execute_query(cur, f"""
            SELECT
                m.odoo_id, m.barcode,
                COALESCE(NULLIF(m.name, ''), '') AS titulo,
                m.cdl_author AS autor,
                COALESCE(m.cdl_editorial, m.gbooks_publisher) AS editorial,
                m.inferred_categories AS categorias,
                CASE WHEN m.description IS NOT NULL AND m.description <> '' THEN 1 ELSE 0 END AS tiene_desc,
                m.supplier_names AS proveedor,
                COALESCE(m.cdl_image_url, m.gbooks_thumbnail) AS imagen,
                m.cdl_fetched_at, m.gbooks_fetched_at, m.suppliers_synced_at
            FROM odoo_books_mirror m
            WHERE {where_sql}
            ORDER BY m.odoo_id
            LIMIT ? OFFSET ?
        """, tuple(params) + (per_page, offset))

        cols = [c[0] for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        for r in rows:
            for k in ("cdl_fetched_at", "gbooks_fetched_at", "suppliers_synced_at"):
                if r.get(k) is not None:
                    r[k] = str(r[k])
        return JSONResponse(content={
            "total": total, "page": page, "per_page": per_page,
            "pages": (total + per_page - 1) // per_page,
            "rows": rows,
        })
    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        return JSONResponse(status_code=500, content={"error": f"{type(e).__name__}: {e}"})
    finally:
        conn.close()


@app.get("/api/v1/odoo/mirror/book/{odoo_id}", tags=["Odoo"])
async def odoo_mirror_book_detail(odoo_id: int):
    """Vista 360 de un libro: mirror + JOIN con books (CDL) + distributor_books."""
    import db as dbmod
    conn = dbmod.get_connection()
    cur = conn.cursor()
    try:
        dbmod.execute_query(cur, """
            SELECT m.*, b.author AS books_author, b.editorial AS books_editorial,
                   b.weight AS books_weight, b.height AS books_height,
                   b.width AS books_width, b.translator AS books_translator,
                   b.illustrator AS books_illustrator, b.collection AS books_collection,
                   b.url AS books_url, b.image_url AS books_image,
                   d.fuente AS dist_fuente, d.author AS dist_author,
                   d.editorial AS dist_editorial, d.price AS dist_price
            FROM odoo_books_mirror m
            LEFT JOIN books b ON m.barcode = b.isbn
            LEFT JOIN distributor_books d ON m.barcode = d.isbn
            WHERE m.odoo_id = ?
        """, (odoo_id,))
        row = cur.fetchone()
        if not row:
            return JSONResponse(status_code=404, content={"error": "not found"})
        cols = [c[0] for c in cur.description]
        d = dict(zip(cols, row))
        from decimal import Decimal
        for k, v in list(d.items()):
            if isinstance(v, Decimal):
                d[k] = float(v)
            elif hasattr(v, "isoformat"):
                d[k] = v.isoformat()
        return JSONResponse(content=d)
    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        return JSONResponse(status_code=500, content={"error": f"{type(e).__name__}: {e}"})
    finally:
        conn.close()


@app.get("/api/v1/odoo/mirror/suppliers-list", tags=["Odoo"])
async def odoo_mirror_suppliers_list():
    """Top proveedores por conteo. Util como datalist en filtros de browse."""
    import db as dbmod
    conn = dbmod.get_connection()
    cur = conn.cursor()
    try:
        dbmod.execute_query(cur, """
            SELECT supplier_names, COUNT(*) AS n
            FROM odoo_books_mirror
            WHERE supplier_names IS NOT NULL AND supplier_names <> ''
            GROUP BY supplier_names
            ORDER BY n DESC
            LIMIT 50
        """)
        rows = [{"supplier": r[0], "count": r[1]} for r in cur.fetchall()]
        return JSONResponse(content={"suppliers": rows})
    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        return JSONResponse(status_code=500, content={"error": f"{type(e).__name__}: {e}"})
    finally:
        conn.close()


@app.get("/api/v1/odoo/mirror/export.csv", tags=["Odoo"])
async def odoo_mirror_export_csv(
    only_with_categories: bool = Query(
        False,
        description="Si True, solo libros con categoria. Default: todos.",
    ),
):
    """
    Descarga TODO el catalogo como CSV. JOIN automatico con books (CDL),
    distributor_books (XLSX) y datos de Google Books para sacar los
    campos mas ricos por libro (autor, peso, altura, traductor, etc.).
    Streamea sin cargar todo a memoria.
    """
    import odoo_mirror
    from fastapi.responses import StreamingResponse
    fname = "libros_completo.csv" if not only_with_categories else "libros_con_categorias.csv"
    headers = {
        "Content-Disposition": f'attachment; filename="{fname}"'
    }
    # text/csv con charset utf-8 + BOM en el body -> Excel ES abre como UTF-8
    # con ';' como separador, sin tildes rotas (Ã©)
    return StreamingResponse(
        odoo_mirror.export_csv_streaming(only_with_categories=only_with_categories),
        media_type="text/csv; charset=utf-8",
        headers=headers,
    )


# ─── REST API — Import desde distribuidores (Excel -> Postgres) ──────

@app.post("/api/v1/distributors/import", tags=["Distribuidores"])
async def distributors_import(
    file: UploadFile = File(..., description="XLSX de un distribuidor (ANAYA, PLANETA, PODIPRINT...)"),
    fuente: str = Query(None, description="Etiqueta de distribuidor. Si vacio, se adivina del nombre del archivo."),
    batch_size: int = Query(500, ge=100, le=2000),
):
    """
    Sube un Excel del catalogo de un distribuidor y lo upserta a la tabla
    `distributor_books` (PK por ISBN). Si el ISBN ya existe, se actualizan
    los campos con los del XLSX nuevo. Idempotente: re-subir el mismo
    archivo no duplica.
    """
    import distributor_import
    import threading
    import sys

    if distributor_import.get_import_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Otro import esta corriendo."
        })

    content = await file.read()
    fuente_hint = fuente or distributor_import._guess_fuente_from_path(file.filename or "")

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        try:
            distributor_import.import_xlsx_bytes(
                content, fuente_hint=fuente_hint, batch_size=batch_size
            )
        except Exception:
            pass

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={
        "status": "started",
        "filename": file.filename,
        "fuente": fuente_hint,
        "size_bytes": len(content),
    })


@app.get("/api/v1/distributors/status", tags=["Distribuidores"])
async def distributors_status():
    """Estado del ultimo import + total de filas en distributor_books."""
    import distributor_import
    return JSONResponse(content=distributor_import.get_import_status())


@app.get("/api/v1/distributors/stats", tags=["Distribuidores"])
async def distributors_stats():
    """Conteo por fuente + cross-stats vs odoo_books_mirror."""
    import distributor_import
    from db import get_connection, execute_query, IS_POSTGRES

    by_source = distributor_import.count_by_source()
    total = sum(s["count"] for s in by_source)

    # Cuantos de los distributor_books estan tambien en Odoo (matching ISBN/barcode)
    overlap = 0
    only_dist = 0
    try:
        conn = get_connection()
        cur = conn.cursor()
        execute_query(cur, """
            SELECT COUNT(*) FROM distributor_books d
            WHERE EXISTS (
                SELECT 1 FROM odoo_books_mirror m WHERE m.barcode = d.isbn
            )
        """)
        overlap = cur.fetchone()[0]
        execute_query(cur, """
            SELECT COUNT(*) FROM distributor_books d
            WHERE NOT EXISTS (
                SELECT 1 FROM odoo_books_mirror m WHERE m.barcode = d.isbn
            )
        """)
        only_dist = cur.fetchone()[0]
        conn.close()
    except Exception:
        pass

    return JSONResponse(content={
        "total_distributor_books": total,
        "by_source": by_source,
        "overlap_with_odoo": overlap,
        "only_in_distributors_not_in_odoo": only_dist,
    })


# ─── REST API — UDL (fichero de disponibilidad quincenal) ────────────

@app.post("/api/v1/udl/import", tags=["UDL"])
async def udl_import(
    file: UploadFile = File(..., description="Fichero de disponibilidad de UDL (TXT, CP850, tabulado)"),
    dry_run: bool = Query(True, description="En seco no escribe nada: solo dice que haria"),
):
    """
    Mete el fichero de disponibilidad de UDL en libros_proveedor.

    UDL es el unico de los dieciseis proveedores que no manda CEGALD.
    Mandan este fichero cada ~15 dias y hasta ahora habia que cargarlo a
    mano. Estar en el fichero significa estar disponible, asi que todo
    entra con stock 1 y lo que no viene se apaga.

    VA EN SECO POR DEFECTO. Para escribir de verdad, dry_run=false. Es al
    reves que el resto de la casa a proposito: este fichero reemplaza el
    catalogo entero de un proveedor, y una pasada en seco antes cuesta
    diez segundos.
    """
    import udl_stock
    import threading
    import sys

    if udl_stock.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay una importacion de UDL corriendo."
        })

    contenido = await file.read()
    nombre = file.filename or "udl.txt"

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        try:
            udl_stock.importar_bytes(contenido, nombre, dry_run=dry_run)
        except Exception:
            pass

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    return JSONResponse(content={
        "status": "started",
        "filename": nombre,
        "dry_run": dry_run,
        "size_bytes": len(contenido),
    })


@app.get("/api/v1/udl/status", tags=["UDL"])
async def udl_status():
    """Estado de la ultima importacion de UDL."""
    import udl_stock
    return JSONResponse(content=udl_stock.get_status())


# ─── REST API — CDL ISBN Index (sitemap-based fast path) ─────────────

@app.post("/api/v1/cdl/build-isbn-index", tags=["Odoo"])
async def cdl_build_isbn_index():
    """
    Lee el sitemap-cdl-libros-tematicas y popula la tabla cdl_isbn_index.
    Job en background. Una vez completado, el scraper de Odoo puede usar
    direct-URL en vez de search→click para libros conocidos.
    """
    import threading
    import sys

    if get_isbn_index_job_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "ISBN index job ya está corriendo."
        })

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(run_build_isbn_index_job())
        finally:
            new_loop.close()

    t = threading.Thread(target=_run_in_thread, daemon=True)
    t.start()
    await asyncio.sleep(1)
    return JSONResponse(content={"status": "started"})


@app.get("/api/v1/cdl/isbn-index/status", tags=["Odoo"])
async def cdl_isbn_index_status():
    """Estado del job + cuantos ISBNs hay indexados en BD."""
    job = get_isbn_index_job_status()
    job["total_indexed"] = get_isbn_index_count()
    return JSONResponse(content=job)


# ─── REST API — Telegram notifications ────────────────────────────────

@app.post("/api/v1/notify/test", tags=["Notificaciones"])
async def notify_test():
    """
    Manda un mensaje de prueba al Telegram configurado para verificar que
    TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID son correctos.
    """
    import notify as nfy
    if not nfy.is_configured():
        return JSONResponse(status_code=400, content={
            "status": "error",
            "message": "TELEGRAM_BOT_TOKEN y/o TELEGRAM_CHAT_ID no estan configurados.",
            "worker": os.environ.get("WORKER_NAME", "default"),
        })
    ok = await nfy.send_telegram(
        "✅ *Test de notificacion*\nSi ves esto en tu celular, el bot esta listo."
    )
    if ok:
        return JSONResponse(content={"status": "sent", "worker": os.environ.get("WORKER_NAME", "default")})
    return JSONResponse(status_code=502, content={
        "status": "error",
        "message": "No se pudo entregar el mensaje. Revisa el token y el chat_id."
    })


@app.get("/api/v1/notify/status", tags=["Notificaciones"])
async def notify_status():
    """¿Esta configurado el Telegram en este server?"""
    import notify as nfy
    return JSONResponse(content={
        "configured": nfy.is_configured(),
        "worker": os.environ.get("WORKER_NAME", "default"),
    })


@app.get("/api/v1/proxies/status", tags=["Diagnostico"])
async def proxies_status():
    """
    Lista los proxies cargados desde la env var PROXY_POOL al arrancar.
    Si esta vacio, el server saldra con su IP directa hacia CDL.
    Incluye shard info — util para multi-worker (Server A + Server B).
    """
    from scraper import PROXY_POOL, PROXY_URL, parse_proxy
    import odoo_mirror
    parsed = []
    for spec in PROXY_POOL:
        p = parse_proxy(spec)
        if p:
            parsed.append({"server": p["server"], "auth": bool(p.get("username"))})
        else:
            parsed.append({"server": None, "raw": spec[:30], "error": "invalid format"})
    return JSONResponse(content={
        "worker": os.environ.get("WORKER_NAME", "default"),
        "shard_index": odoo_mirror.WORKER_SHARD_INDEX,
        "shard_count": odoo_mirror.WORKER_SHARD_COUNT,
        "shard_clause": odoo_mirror._shard_clause(),
        "proxy_pool_count": len(PROXY_POOL),
        "proxy_pool_valid": sum(1 for p in parsed if p.get("server")),
        "proxies": parsed,
        "proxy_url_legacy": bool(PROXY_URL),
    })


@app.get("/api/v1/proxies/health", tags=["Diagnostico"])
async def proxies_health():
    """
    Estado del tracker de health por proxy. Muestra fallos consecutivos,
    totales, si esta marcada muerta, y desde cuando.
    Los browsers nuevos saltan automaticamente las proxies muertas y los
    jobs caen a IP directa si TODAS mueren.
    """
    import proxy_health as ph
    return JSONResponse(content={
        "dead_threshold": ph.DEAD_THRESHOLD,
        "proxies": ph.snapshot(),
    })


@app.post("/api/v1/proxies/health/reset", tags=["Diagnostico"])
async def proxies_health_reset():
    """Resetea TODAS las proxies a vivas. Util tras un episodio de bloqueo
    temporal de CDL (cuando Webshare las habilita de nuevo)."""
    import proxy_health as ph
    ph.reset_all()
    return JSONResponse(content={"status": "reset_ok"})


@app.post("/api/v1/proxies/healthcheck", tags=["Diagnostico"])
async def proxies_healthcheck():
    """
    Prueba cada proxy contactando https://api.ipify.org para ver que IP
    aparece desde el lado del destino. Si la IP devuelta es la del proxy,
    funciona; si timeout o ConnectionError, el proxy esta muerto.
    Util tras un redeploy para detectar proxies bloqueados antes de
    arrancar un job.
    """
    import aiohttp
    from scraper import PROXY_POOL, parse_proxy

    if not PROXY_POOL:
        return JSONResponse(content={"error": "PROXY_POOL vacio", "results": []})

    async def _check_one(spec: str):
        proxy = parse_proxy(spec)
        if not proxy:
            return {"spec": spec[:30], "ok": False, "error": "invalid format"}
        proxy_url = proxy["server"]
        if proxy.get("username"):
            host = proxy_url.replace("http://", "")
            proxy_url = f"http://{proxy['username']}:{proxy['password']}@{host}"
        try:
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.get("https://api.ipify.org?format=json", proxy=proxy_url) as resp:
                    body = await resp.json()
                    return {"spec": proxy["server"], "ok": True, "exit_ip": body.get("ip")}
        except Exception as e:
            return {"spec": proxy["server"], "ok": False, "error": f"{type(e).__name__}: {str(e)[:100]}"}

    results = await asyncio.gather(*(_check_one(s) for s in PROXY_POOL))
    ok_count = sum(1 for r in results if r.get("ok"))
    return JSONResponse(content={
        "checked": len(results),
        "alive": ok_count,
        "dead": len(results) - ok_count,
        "results": results,
    })


@app.get("/api/v1/gbooks/lookup", tags=["Diagnostico"])
async def gbooks_lookup(isbn: str = Query(..., description="ISBN-10 o ISBN-13", min_length=10)):
    """
    Prueba directa a Google Books con un ISBN. Devuelve los datos normalizados
    que el enricher usaria para ese libro, sin escribir nada a Odoo.
    Util para verificar que la cascada funciona antes de arrancar el job.
    """
    import google_books
    try:
        data = await google_books.fetch_by_isbn_with_session(isbn)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": f"{type(e).__name__}: {e}"})
    if not data:
        return JSONResponse(status_code=404, content={"isbn": isbn, "found": False})
    return JSONResponse(content={"isbn": isbn, "found": True, "data": data})


@app.post("/api/v1/notify/telegram-webhook", tags=["Notificaciones"])
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(None),
):
    """
    Endpoint publico que recibe updates de Telegram. Telegram llama aqui
    cuando alguien manda un mensaje al bot. Procesa comandos como /status.

    Seguridad:
      1. Si TELEGRAM_WEBHOOK_SECRET esta seteado, verifica el header.
      2. handle_command() verifica que el chat_id sea el autorizado.
    """
    expected_secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
    if expected_secret and x_telegram_bot_api_secret_token != expected_secret:
        return JSONResponse(status_code=403, content={"ok": False, "error": "bad secret"})

    try:
        update = await request.json()
    except Exception:
        return JSONResponse(content={"ok": True})

    message = update.get("message") or update.get("edited_message")
    if not message:
        return JSONResponse(content={"ok": True})

    import notify as nfy
    reply = await nfy.handle_command(message)
    if reply:
        await nfy.send_telegram(reply)
    return JSONResponse(content={"ok": True})


@app.post("/api/v1/notify/setup-webhook", tags=["Notificaciones"])
async def notify_setup_webhook(request: Request):
    """
    Registra este server como webhook target del bot de Telegram.
    Lo llamas UNA VEZ, manualmente, desde el server que quieres que
    responda los comandos. Telegram solo guarda una URL — si lo llamas
    desde otro server despues, queda apuntando ahi.

    Telegram exige HTTPS. Forzamos el esquema https en la URL armada desde
    el Host header (el dominio publico). Si por alguna razon queres
    overridear (ej. dominio custom), seteas WEBHOOK_BASE_URL.
    """
    import notify as nfy
    if not nfy.TELEGRAM_BOT_TOKEN:
        return JSONResponse(status_code=400, content={
            "status": "error", "message": "TELEGRAM_BOT_TOKEN no configurado en este server"
        })

    override = os.environ.get("WEBHOOK_BASE_URL", "").rstrip("/")
    if override:
        base = override if override.startswith("http") else f"https://{override}"
    else:
        # Detras de Traefik/nginx el scheme de request.url es http; usamos el
        # Host header (lo que el cliente ve) y forzamos https.
        host = request.headers.get("host") or request.url.netloc
        base = f"https://{host}"
    webhook_url = f"{base}/api/v1/notify/telegram-webhook"
    secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
    result = await nfy.register_webhook(webhook_url, secret=secret)
    return JSONResponse(content={
        "webhook_url": webhook_url,
        "telegram_response": result,
        "worker": os.environ.get("WORKER_NAME", "default"),
    })


@app.post("/api/v1/notify/delete-webhook", tags=["Notificaciones"])
async def notify_delete_webhook():
    """Quita el webhook (apaga los comandos sin tocar el token)."""
    import notify as nfy
    result = await nfy.delete_webhook()
    return JSONResponse(content={"telegram_response": result})


@app.get("/api/v1/odoo/notfound/export", tags=["Odoo"])
async def odoo_notfound_export(background_tasks: BackgroundTasks):
    """Exporta los libros no encontrados en CDL a Excel."""
    import uuid as _uuid
    file_path = f"notfound_{_uuid.uuid4().hex[:8]}.xlsx"
    try:
        conn = dbmod.get_connection()
        df = pd.read_sql_query(
            "SELECT odoo_id, barcode, name, reason, attempts, "
            "first_seen, last_attempt FROM notfound_books ORDER BY last_attempt DESC",
            conn,
        )
        conn.close()
        df.to_excel(file_path, index=False)
        background_tasks.add_task(
            lambda: os.remove(file_path) if os.path.exists(file_path) else None
        )
        return FileResponse(
            path=file_path,
            filename="Libros_No_Encontrados.xlsx",
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "status": "error", "message": f"Error exportando Excel: {e}"
        })


if __name__ == "__main__":
    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=True)


# ─── Shopify: auditar, generar fichas, publicar ──────────────────────

def _shopify_en_hilo(fn, *args, **kwargs):
    """Lanza un job de Shopify en segundo plano con su propio event loop."""
    import threading
    import sys

    def _run():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            fn(*args, **kwargs)
        finally:
            loop.close()

    threading.Thread(target=_run, daemon=True).start()


@app.get("/api/v1/shopify/estado", tags=["Shopify"])
async def shopify_estado(con_tienda: bool = Query(False, description="consultar Shopify en vivo")):
    """
    Cuantos productos hay publicados, cuantas fichas generadas sin subir y
    cuantos libros quedan por publicar, con el motivo de los descartados.
    """
    import shopify_pub as sp
    out = {
        "resumen": sp.resumen(),
        "candidatos": len(sp.candidatos_sin_publicar()),
        "descartados": sp.candidatos_descartados(),
        "job": sp.get_status(),
    }
    if con_tienda:
        try:
            import shopify_api as sa
            out["tienda"] = sa.info_tienda()
            out["productos_en_shopify"] = sa.contar_productos()
        except Exception as e:
            out["tienda_error"] = f"{type(e).__name__}: {e}"
    return JSONResponse(content=out)


@app.post("/api/v1/shopify/auditar", tags=["Shopify"])
async def shopify_auditar(escribir: bool = Query(True, description="anotar los que falten")):
    """
    Compara la tienda con nuestra tabla. Los productos que estan en Shopify y
    no teniamos fichados se anotan como publicados, para no regenerarlos.
    """
    import shopify_pub as sp
    if sp.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay un job de Shopify corriendo."})
    _shopify_en_hilo(sp.auditar, escribir)
    return JSONResponse(content={"status": "started", "accion": "auditar"})


@app.post("/api/v1/shopify/generar", tags=["Shopify"])
async def shopify_generar(
    limite: int | None = Query(None, ge=1, description="cuantas fichas generar"),
    concurrencia: int | None = Query(None, ge=1, le=30),
):
    """
    Genera con IA las fichas de los libros pendientes y las deja guardadas.
    NO publica nada: eso es el paso siguiente.
    """
    import shopify_pub as sp
    if sp.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay un job de Shopify corriendo."})
    _shopify_en_hilo(sp.generar_fichas, limite, concurrencia)
    return JSONResponse(content={"status": "started", "accion": "generar",
                                  "limite": limite})


@app.post("/api/v1/shopify/descartar-generadas", tags=["Shopify"])
async def shopify_descartar_generadas(
    dry_run: bool = Query(True, description="True = solo decir cuantas borraria"),
):
    """
    Borra las fichas aun sin publicar para poder regenerarlas.

    Lo publicado no se toca. Sirve cuando una tanda sale mal -texto corrupto,
    un prompt que habia que corregir- y hay que rehacerla: sin esto no se
    puede, porque una ficha ya escrita deja de contar como candidata.
    """
    import shopify_pub as sp
    if sp.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay un job de Shopify corriendo."})
    return JSONResponse(content=sp.descartar_generadas(dry_run=dry_run))


@app.post("/api/v1/shopify/publicar", tags=["Shopify"])
async def shopify_publicar(
    limite: int | None = Query(None, ge=1),
    dry_run: bool = Query(True, description="True = solo decir que subiria"),
):
    """
    Sube a Shopify las fichas generadas. Tope diario por el limite de Shopify
    (1.000 variantes nuevas al dia). Empezar siempre con dry_run.
    """
    import shopify_pub as sp
    if sp.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay un job de Shopify corriendo."})
    if dry_run:
        return JSONResponse(content=sp.publicar(limite=limite, dry_run=True))
    _shopify_en_hilo(sp.publicar, limite, False)
    return JSONResponse(content={"status": "started", "accion": "publicar"})


@app.post("/api/v1/shopify/reparar", tags=["Shopify"])
async def shopify_reparar(
    limite: int | None = Query(None, ge=1),
    desde: str = Query("2026-11-27", description="Desde que cargado_en reparar"),
    dry_run: bool = Query(True, description="True = solo decir que repararia"),
):
    """
    Completa los libros que se publicaron a medias: precio, portada, SKU,
    peso y metafields. No los borra ni los regenera, reenvia la ficha que ya
    teniamos. Empezar con dry_run, y la primera de verdad con limite bajo.
    """
    import shopify_pub as sp
    if sp.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay un job de Shopify corriendo."})
    if dry_run:
        return JSONResponse(content=sp.reparar_publicados(
            dry_run=True, limite=limite, desde=desde))
    _shopify_en_hilo(sp.reparar_publicados, False, limite, desde)
    return JSONResponse(content={"status": "started", "accion": "reparar"})


@app.get("/api/v1/informes/mojibake", tags=["Informes"])
async def informe_mojibake(limite: int = Query(20, ge=1, le=100)):
    """Cuantos titulos llevan texto mal decodificado y que secuencias son."""
    import shopify_pub as sp
    return JSONResponse(content=sp.mojibake_resumen(limite=limite))


@app.get("/api/v1/shopify/precios/faltantes", tags=["Shopify"])
async def shopify_precios_faltantes(limite: int = Query(20, ge=1, le=200)):
    """
    Libros vendibles que estan a 0,00 y de donde podria salir su precio.
    """
    import shopify_pub as sp
    return JSONResponse(content=sp.precios_faltantes(limite=limite))


@app.get("/api/v1/shopify/portadas/resumen", tags=["Shopify"])
async def shopify_portadas_resumen():
    """
    Cuantos libros publicados tienen existencias y a cuantos de esos les
    falta la portada.
    """
    import shopify_pub as sp
    return JSONResponse(content=sp.portadas_resumen())


@app.post("/api/v1/shopify/portadas-de-relleno", tags=["Shopify"])
async def shopify_portadas_de_relleno(
    limite: int | None = Query(None, ge=1),
    a_borrador: bool = Query(True, description="Sacarlos del escaparate"),
    dry_run: bool = Query(True, description="True = solo decir cuantos son"),
):
    """
    Quita la imagen generica de "sin portada" del proveedor a los libros que
    salieron con ella de cubierta, y por defecto los pasa a borrador hasta que
    tengan una de verdad.
    """
    import shopify_pub as sp
    if sp.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay un job de Shopify corriendo."})
    if dry_run:
        return JSONResponse(content=sp.portadas_de_relleno(
            dry_run=True, a_borrador=a_borrador, limite=limite))
    _shopify_en_hilo(sp.portadas_de_relleno, False, a_borrador, limite)
    return JSONResponse(content={"status": "started", "accion": "portadas"})


@app.post("/api/v1/shopify/exportar", tags=["Shopify"])
async def shopify_exportar(estado: str = Query("generado")):
    """Escribe el XLSX Matrixify de las fichas en ese estado."""
    import shopify_pub as sp
    if sp.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay un job de Shopify corriendo."})
    return JSONResponse(content=sp.exportar_xlsx(estado=estado))


@app.get("/api/v1/shopify/descargar/{fichero}", tags=["Shopify"])
async def shopify_descargar(fichero: str):
    """Descarga un XLSX generado. Protegido por la auth de la app."""
    from fastapi.responses import FileResponse
    import shopify_pub as sp
    if "/" in fichero or "\\" in fichero or ".." in fichero:
        return JSONResponse(status_code=400, content={"error": "nombre no valido"})
    ruta = os.path.join(sp.DIR_SALIDA, fichero)
    if not os.path.isfile(ruta):
        return JSONResponse(status_code=404, content={"error": "no existe"})
    return FileResponse(ruta, filename=fichero, media_type=
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.get("/api/v1/shopify/ficheros", tags=["Shopify"])
async def shopify_ficheros():
    """XLSX disponibles para descargar, del mas reciente al mas antiguo."""
    import shopify_pub as sp
    try:
        nombres = [f for f in os.listdir(sp.DIR_SALIDA)
                   if f.startswith("Kalamo_Matrixify_") and f.endswith(".xlsx")]
    except FileNotFoundError:
        nombres = []
    from datetime import datetime as _dt
    ficheros = []
    for n in sorted(nombres, reverse=True)[:20]:
        ruta = os.path.join(sp.DIR_SALIDA, n)
        ficheros.append({"nombre": n,
                         "mb": round(os.path.getsize(ruta) / 1024 / 1024, 1),
                         "cuando": _dt.fromtimestamp(
                             os.path.getmtime(ruta)).isoformat()})
    return JSONResponse(content={"ficheros": ficheros})


@app.post("/api/v1/shopify/stop", tags=["Shopify"])
async def shopify_stop():
    import shopify_pub as sp
    if sp.stop():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No hay job de Shopify corriendo."})


# ─── Vigilante: salud del sistema ────────────────────────────────────

@app.get("/api/v1/vigilante/estado", tags=["Vigilante"])
async def vigilante_estado():
    """Ultima revision hecha y estado del cron del vigilante."""
    import vigilante
    return JSONResponse(content={
        "ultima": vigilante.get_estado(),
        "cron": vigilante.get_cron_status(),
    })


@app.post("/api/v1/vigilante/revisar", tags=["Vigilante"])
async def vigilante_revisar(
    arreglar: bool = Query(True, description="arreglar lo que sea seguro"),
):
    """
    Pasa todas las comprobaciones ahora mismo. Con arreglar=true levanta los
    crones parados y libera los locks atascados; el resto solo lo reporta.
    """
    import vigilante
    return JSONResponse(content=await vigilante.revisar(arreglar=arreglar))


@app.get("/api/v1/vigilante/historial", tags=["Vigilante"])
async def vigilante_historial(limit: int = Query(25, ge=1, le=100)):
    """Las ultimas revisiones registradas, con lo que cambio en cada una."""
    import audit_log
    return JSONResponse(content={
        "revisiones": audit_log.get_events(categoria="vigilante", limit=limit),
    })


@app.post("/api/v1/vigilante/cron/start", tags=["Vigilante"])
async def vigilante_cron_start():
    """
    Deja el vigilante corriendo. Para que arranque solo tras un reinicio:
    VIGILANTE_ENABLED=1.
    """
    import vigilante
    if vigilante.start_cron():
        return JSONResponse(content={"status": "started",
                                      "interval_s": vigilante.INTERVALO_S})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "Ya estaba corriendo o sin event loop."})


@app.post("/api/v1/vigilante/cron/stop", tags=["Vigilante"])
async def vigilante_cron_stop():
    import vigilante
    if vigilante.stop_cron():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No estaba corriendo."})


# ─── Stock de Odoo a Shopify, por nuestra cuenta ─────────────────────

@app.post("/api/v1/shopify/stock/exportar-inventario", tags=["Shopify"])
async def shopify_stock_exportar():
    """
    Trae de Shopify el identificador de inventario de cada libro. Hace falta
    una vez antes de sincronizar: para escribir stock no vale el ISBN, hace
    falta el inventoryItemId de la variante. Tarda unos minutos.
    """
    import threading
    import shopify_stock

    if shopify_stock.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay una operacion corriendo."})
    threading.Thread(target=shopify_stock.exportar_inventario,
                     daemon=True).start()
    return JSONResponse(content={"status": "started"})


@app.post("/api/v1/shopify/stock/sincronizar", tags=["Shopify"])
async def shopify_stock_sincronizar(
    dry_run: bool = Query(True, description="empezar siempre por aqui"),
    completo: bool = Query(False, description="ignorar el marcapaginas"),
    limite: int | None = Query(None, ge=1),
):
    """
    Lleva a Shopify el stock que ha cambiado en Odoo. Con dry_run=true dice
    cuantos libros cambiaria y una muestra, sin tocar la tienda.

    La cantidad publicada es el total de Odoo sumando los catorce almacenes,
    que es lo que se puede servir.
    """
    import threading
    import sys
    import shopify_stock

    if shopify_stock.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay una sincronizacion corriendo."})

    if dry_run:
        return JSONResponse(content=await shopify_stock.sincronizar(
            dry_run=True, completo=completo, limite=limite))

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(shopify_stock.sincronizar(
                dry_run=False, completo=completo, limite=limite))
        finally:
            new_loop.close()

    threading.Thread(target=_run_in_thread, daemon=True).start()
    return JSONResponse(content={"status": "started", "completo": completo,
                                 "limite": limite})


@app.post("/api/v1/shopify/publicacion/cron/start", tags=["Shopify"])
async def shopify_pub_cron_start():
    """
    Deja la publicacion corriendo sola: cada dia genera fichas y sube hasta
    el tope de Shopify. Para apagarla, SHOPIFY_PUB_CRON_ENABLED=0.
    """
    import shopify_pub
    if shopify_pub.start_cron():
        return JSONResponse(content={"status": "started",
                                     "hora": shopify_pub.HORA_PUBLICAR})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "Ya estaba corriendo o sin event loop."})


@app.post("/api/v1/shopify/publicacion/cron/stop", tags=["Shopify"])
async def shopify_pub_cron_stop():
    import shopify_pub
    if shopify_pub.stop_cron():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No estaba corriendo."})


@app.get("/api/v1/shopify/publicacion/cron/estado", tags=["Shopify"])
async def shopify_pub_cron_estado():
    import shopify_pub
    return JSONResponse(content=shopify_pub.get_cron_status())


@app.get("/api/v1/shopify/stock/estado", tags=["Shopify"])
async def shopify_stock_estado():
    """Avance o resultado de la ultima operacion de stock."""
    import shopify_stock
    import db as _db
    out = {"job": shopify_stock.get_status(),
           "cron": shopify_stock.get_cron_status()}
    try:
        conn = _db.get_connection()
        cur = conn.cursor()
        cur.execute(f"""SELECT count(*), count(inventory_item_gid),
                               max(leido_en), max(escrito_en)
                        FROM {shopify_stock.TABLA}""")
        n, con_item, leido, escrito = cur.fetchone()
        cur.execute("""SELECT ultimo_timestamp, ultima_ejecucion, items_procesados
                       FROM sync_state WHERE entidad = %s""",
                    (shopify_stock.ENTIDAD,))
        r = cur.fetchone()
        conn.close()
        out["inventario"] = {
            "libros": n, "con_identificador": con_item,
            "ultima_lectura": leido.isoformat() if leido else None,
            "ultima_escritura": escrito.isoformat() if escrito else None,
        }
        out["marcapaginas"] = {
            "hasta": str(r[0]) if r and r[0] else None,
            "ultima_corrida": r[1].isoformat() if r and r[1] else None,
            "ultimos_items": r[2] if r else None,
        } if r else {}
    except Exception as e:
        out["error"] = str(e)[:200]
    return JSONResponse(content=out)


@app.post("/api/v1/shopify/stock/cron/start", tags=["Shopify"])
async def shopify_stock_cron_start():
    """
    Deja el stock sincronizandose solo: rapida cada hora y completa una vez
    al dia de madrugada. La completa hace falta porque es la unica que
    detecta los libros que se quedaron sin existencias.

    Para que arranque solo tras un reinicio: SHOPIFY_STOCK_CRON_ENABLED=1.
    """
    import shopify_stock
    if shopify_stock.start_cron():
        return JSONResponse(content={
            "status": "started",
            "interval_s": shopify_stock.CRON_INTERVAL_S,
            "hora_completa": shopify_stock.HORA_COMPLETA})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "Ya estaba corriendo o sin event loop."})


@app.post("/api/v1/shopify/stock/cron/stop", tags=["Shopify"])
async def shopify_stock_cron_stop():
    import shopify_stock
    if shopify_stock.stop_cron():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No estaba corriendo."})


@app.post("/api/v1/shopify/stock/parar", tags=["Shopify"])
async def shopify_stock_parar():
    import shopify_stock
    if shopify_stock.stop():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No estaba corriendo."})


# ─── Catalogo publicable: el contrato para quien vende ───────────────

@app.get("/api/v1/catalogo-publicable", tags=["Catalogo publicable"])
async def catalogo_publicable_leer(
    desde: str | None = Query(None, description="solo lo cambiado despues de esta fecha (ISO)"),
    con_stock: bool = Query(True, description="solo lo que se puede vender"),
    limite: int = Query(1000, ge=1, le=50000),
    offset: int = Query(0, ge=0),
):
    """
    Lo que se puede vender AHORA, una fila por ISBN y ya filtrado.

    Esta es la tabla que deben leer los feeds -marketplace incluido- en vez
    de libros_proveedor, que es una tabla de trabajo sin filtrar: alli el
    stock de un proveedor pausado, mudo o con el dato rancio sigue como si
    nada. El 19/08 eran 309.517 libros de 674.642.

    Con `desde` se piden solo los cambios: sirve para refrescar sin bajar
    el catalogo entero. Las filas retiradas salen con stock 0, no
    desaparecen, para que el feed sepa que hay que darlas de baja.
    """
    import catalogo_publicable as cp
    import db as _db
    conn = _db.get_connection()
    cur = conn.cursor()
    try:
        cond, params = [], []
        if con_stock:
            cond.append("stock > 0")
        if desde:
            cond.append("actualizado_en > %s")
            params.append(desde)
        where = ("WHERE " + " AND ".join(cond)) if cond else ""
        cur.execute(f"SELECT count(*) FROM {cp.TABLA} {where}", params)
        total = cur.fetchone()[0]
        cur.execute(f"""
            SELECT isbn, titulo, stock, precio_marketplace, precio_web,
                   precio_odoo, proveedor, precio_coste, confirmado_en,
                   actualizado_en
            FROM {cp.TABLA} {where}
            ORDER BY actualizado_en DESC, isbn
            LIMIT %s OFFSET %s
        """, params + [limite, offset])
        cols = ["isbn", "titulo", "stock", "precio_marketplace", "precio_web",
                "precio_odoo", "proveedor", "precio_coste", "confirmado_en",
                "actualizado_en"]
        libros = [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        conn.close()
    return JSONResponse(content=jsonable_encoder({
        "total": total, "devueltos": len(libros),
        "limite": limite, "offset": offset, "libros": libros,
    }))


@app.post("/api/v1/catalogo-publicable/refrescar", tags=["Catalogo publicable"])
async def catalogo_publicable_refrescar(
    dry_run: bool = Query(False, description="solo contar, sin escribir"),
):
    """Reconstruye el catalogo publicable desde Odoo. Tarda unos minutos."""
    import threading
    import sys
    import catalogo_publicable as cp

    if cp.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay un refresco corriendo."})

    if dry_run:
        return JSONResponse(content=await cp.refrescar(dry_run=True))

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        nl = asyncio.new_event_loop()
        asyncio.set_event_loop(nl)
        try:
            nl.run_until_complete(cp.refrescar(dry_run=False))
        finally:
            nl.close()

    threading.Thread(target=_run_in_thread, daemon=True).start()
    return JSONResponse(content={"status": "started"})


@app.post("/api/v1/catalogo-publicable/cron/start", tags=["Catalogo publicable"])
async def catalogo_publicable_cron_start():
    """
    Deja el catalogo refrescandose solo cada hora. Sin esto, el feed de
    marketplace publica la foto del ultimo refresco manual.
    Para que arranque tras un reinicio: CATALOGO_CRON_ENABLED=1.
    """
    import catalogo_publicable as cp
    if cp.start_cron():
        return JSONResponse(content={"status": "started",
                                     "interval_s": cp.CRON_INTERVAL_S})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "Ya estaba corriendo o sin event loop."})


@app.post("/api/v1/catalogo-publicable/cron/stop", tags=["Catalogo publicable"])
async def catalogo_publicable_cron_stop():
    import catalogo_publicable as cp
    if cp.stop_cron():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No estaba corriendo."})


@app.get("/api/v1/catalogo-publicable/estado", tags=["Catalogo publicable"])
async def catalogo_publicable_estado():
    import catalogo_publicable as cp
    import db as _db
    out = {"job": cp.get_status(), "cron": cp.get_cron_status()}
    try:
        conn = _db.get_connection()
        cur = conn.cursor()
        cur.execute(f"""SELECT count(*), count(*) FILTER (WHERE stock > 0),
                               COALESCE(sum(stock), 0), max(actualizado_en)
                        FROM {cp.TABLA}""")
        n, con, uds, ult = cur.fetchone()
        conn.close()
        out["tabla"] = {"filas": n, "vendibles": con, "unidades": int(uds or 0),
                        "actualizado": ult.isoformat() if ult else None}
    except Exception as e:
        out["error"] = str(e)[:200]
    return JSONResponse(content=out)


# ─── Auditoria de datos: el stock que decimos tener vs el que hay ────

@app.post("/api/v1/auditoria/lanzar", tags=["Auditoria"])
async def auditoria_lanzar():
    """
    Compara libro a libro el stock de cada proveedor con el de su almacen en
    Odoo. Tarda varios minutos porque lee todo el inventario; se sigue con
    /estado. No modifica nada: solo mide.
    """
    import threading
    import sys
    import auditoria

    if auditoria.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay una auditoria corriendo."})

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(auditoria.auditar())
        finally:
            new_loop.close()

    threading.Thread(target=_run_in_thread, daemon=True).start()
    return JSONResponse(content={"status": "started"})


@app.get("/api/v1/auditoria/estado", tags=["Auditoria"])
async def auditoria_estado():
    """Resultado de la ultima auditoria, o su avance si esta corriendo."""
    import auditoria
    return JSONResponse(content=auditoria.get_status())


@app.post("/api/v1/auditoria/parar", tags=["Auditoria"])
async def auditoria_parar():
    import auditoria
    if auditoria.stop():
        return JSONResponse(content={"status": "stopping"})
    return JSONResponse(status_code=400, content={
        "status": "error", "message": "No estaba corriendo."})


@app.post("/api/v1/auditoria/crear-faltantes", tags=["Auditoria"])
async def auditoria_crear_faltantes(
    dry_run: bool = Query(True, description="empezar siempre por aqui"),
    limite: int | None = Query(None, ge=1),
    scrapear: bool = Query(True, description="buscar ficha en Casa del Libro antes"),
    solo_proveedor: str | None = Query(None),
):
    """
    Crea en Odoo los libros que un proveedor manda y no estan alli, aunque
    vengan con stock 0. Sirve para que se puedan buscar por ISBN: sin stock
    no se venden igual.

    Se crean ACTIVOS a proposito. Con la regla del ciclo diario (sin precio
    -> archivado) casi todos naceran invisibles, que es justo lo que se
    quiere evitar.
    """
    import threading
    import sys
    import crear_faltantes

    if crear_faltantes.get_status().get("status") == "running":
        return JSONResponse(status_code=409, content={
            "status": "error", "message": "Ya hay una creacion corriendo."})

    if dry_run:
        return JSONResponse(content=await crear_faltantes.crear(
            dry_run=True, limite=limite, scrapear=False,
            solo_proveedor=solo_proveedor))

    def _run_in_thread():
        if sys.platform == 'win32':
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            new_loop.run_until_complete(crear_faltantes.crear(
                dry_run=False, limite=limite, scrapear=scrapear,
                solo_proveedor=solo_proveedor))
        finally:
            new_loop.close()

    threading.Thread(target=_run_in_thread, daemon=True).start()
    return JSONResponse(content={"status": "started", "limite": limite})


@app.get("/api/v1/auditoria/crear-faltantes/estado", tags=["Auditoria"])
async def auditoria_crear_faltantes_estado():
    import crear_faltantes
    return JSONResponse(content=crear_faltantes.get_status())


@app.get("/api/v1/auditoria/historial", tags=["Auditoria"])
async def auditoria_historial(limit: int = Query(20, ge=1, le=100)):
    """Auditorias anteriores, para ver si la fiabilidad mejora o empeora."""
    import audit_log
    return JSONResponse(content={
        "auditorias": audit_log.get_events(categoria="auditoria", limit=limit)})


@app.get("/api/v1/buscar-isbn", tags=["Auditoria"])
async def buscar_isbn(isbn: str = Query(..., description="ISBN o EAN, con o sin guiones")):
    """
    La vida entera de un libro en una consulta: que proveedores lo tienen y
    desde cuando, su ficha, su stock real en cada almacen de Odoo y si esta
    publicado en Shopify con inventario.

    Lo importante es el diagnostico: explica POR QUE un libro con stock no
    se puede comprar en la web, y que boton lo arregla.
    """
    import buscador_isbn
    return JSONResponse(content=await buscador_isbn.buscar(isbn))
