"""
A quien se le compra cada libro.

Decide, para un ISBN y una cantidad, que proveedor deberia servirlo. No
compra, no reserva y no toca la base de datos: devuelve el elegido, los
descartados y el motivo de cada descarte, para que el panel lo pueda
enseñar y una persona lo pueda discutir antes de que salga un pedido.

Tres cosas que parecen obvias y no lo son:

1. La frescura es del PROVEEDOR, no de la fila. En libros_proveedor la
   columna actualizado_en solo se mueve cuando CAMBIA el stock: un libro
   que lleva tres meses con 5 unidades tiene la fila vieja y el dato
   perfecto. Lo que caduca es el ultimo fichero del proveedor, asi que el
   corte se mide contra su envio, igual que en panel_disponibilidad, y con
   el corte de cada uno: 15 dias para UDL, 7 para Podiprint y Distriforma,
   5 para el resto. Un corte global de 48 horas dejaria fuera a tres
   proveedores que funcionan bien.

2. Trece de los dieciseis NO mandan cantidades. En su fichero el stock es
   un si/no y lo guardamos como un 1, por eso su suma de unidades es igual
   a su numero de libros. Preguntarles si tienen 3 no tiene respuesta
   posible: descartarlos por cantidad seria descartarlos por no contestar a
   una pregunta que nunca les hicimos. Se les deja pasar y se avisa de que
   la cantidad no esta confirmada. Quien si manda cantidades se deduce del
   ratio unidades/libros, no de una lista fija que se quedaria vieja el dia
   que alguien cambie de formato.

3. No se puede elegir por precio. El precio del libro es fijo por ley
   (Ley 10/2007): el PVP es el mismo en todos. Lo que cambia es el
   descuento comercial y de eso solo tenemos el de AZETA, que llega por su
   feed de SFTP. Ordenar por precio_con_iva seria ordenar por ruido.

   Por eso el orden no se deduce, se decide. El acta del 26/11/2026 dice
   "priorizar los proveedores directos frente a AZ, debido a sus mejores
   condiciones comerciales" y "utilizar AZ como ultima alternativa", asi
   que eso es lo que se aplica mientras el panel no mande otra cosa.

   El orden ENTRE los directos es indiferente para negocio (confirmado el
   01/12/2026), asi que ahi desempata la frescura del dato: a igualdad de
   condiciones comerciales, mejor comprarle a quien nos dijo hace una hora
   que lo tiene que a quien nos lo dijo hace tres dias. Es un criterio de
   calidad del dato, no comercial, y por eso puede decidirlo el codigo.
"""
import time
from datetime import datetime

import db
import panel_disponibilidad

# Por encima de este ratio unidades/libros damos por hecho que el proveedor
# manda cantidades de verdad. Un proveedor binario da exactamente 1,00.
RATIO_CANTIDADES = 1.05

# Orden de negocio, el que mande el panel. Vacio es lo normal y no es una
# configuracion a medias: la regla del acta (directos primero, AZETA el
# ultimo) mas el desempate por frescura ya dan un orden completo, y entre
# los directos negocio ha dicho que le da igual cual salga.
PREFERENCIA: list[str] = []

# "Utilizar AZ como ultima alternativa" (acta del 26/11/2026). Va aqui y no
# en PREFERENCIA porque no es un orden configurable mas: es una regla de
# negocio sobre quien NO debe ganar mientras haya otro. Una PREFERENCIA
# explicita la pisa, para poder forzar lo contrario desde el panel.
ULTIMA_ALTERNATIVA = {"info@azetadistribuciones.es"}

# Minimo para que un pedido salga, en euros netos. AZETA: 150 € o 4,50 € de
# recargo por forzarlo, y eso ultimo se pide a mano desde su web.
MINIMO_NETO = {"info@azetadistribuciones.es": 150.0}

CACHE_S = 60
_cache_estado: dict | None = None
_cache_en = 0.0

MOTIVOS = {
    "pausado": "proveedor pausado",
    "sin_fichero": "nunca ha mandado fichero",
    "dato_rancio": "su ultimo fichero es mas viejo que su corte",
    "en_retraso": "su fichero va con retraso y se exigio dato fresco",
    "cantidad_insuficiente": "no tiene unidades suficientes",
}


def _estado_proveedores(forzar: bool = False) -> dict[str, dict]:
    """
    Por proveedor: si esta activo, cuanto hace de su ultimo fichero, su
    corte y si manda cantidades. Sale entero de panel_disponibilidad, que
    ya lo calcula para pintar la pestaña y lo cachea.
    """
    global _cache_estado, _cache_en
    if _cache_estado and not forzar and (time.time() - _cache_en) < CACHE_S:
        return _cache_estado

    resumen = panel_disponibilidad.resumen(forzar=forzar)
    out = {}
    for f in resumen.get("proveedores", []):
        email = f.get("email")
        if not email:
            continue
        libros = int(f.get("libros") or 0)
        unidades = int(f.get("unidades") or 0)
        ratio = (unidades / libros) if libros else 0.0
        out[email] = {
            "proveedor_email": email,
            "nombre": f.get("nombre") or email,
            "almacen": f.get("almacen"),
            "activo": bool(f.get("activo", True)),
            "horas": f.get("horas"),
            "corte_dias": f.get("corte_dias"),
            "estado_fichero": f.get("estado"),
            "ultimo_fichero": f.get("ultimo_fichero"),
            "manda_cantidades": ratio > RATIO_CANTIDADES,
            "ratio_unidades": round(ratio, 2),
        }
    _cache_estado, _cache_en = out, time.time()
    return out


def _filas(isbns: list[str]) -> dict[str, list[dict]]:
    """Lo que cada proveedor dice tener de esos ISBN, con stock > 0."""
    if not isbns:
        return {}
    out: dict[str, list[dict]] = {i: [] for i in isbns}
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        for i in range(0, len(isbns), 500):
            trozo = isbns[i:i + 500]
            marcas = ", ".join("?" for _ in trozo)
            db.execute_query(cur, f"""
                SELECT isbn, proveedor_email, stock_disponible, precio_con_iva,
                       stock_actualizado_en
                FROM libros_proveedor
                WHERE isbn IN ({marcas}) AND stock_disponible > 0
            """, tuple(trozo))
            for r in cur.fetchall():
                out.setdefault(str(r[0]), []).append({
                    "proveedor_email": r[1],
                    "stock_disponible": int(r[2] or 0),
                    "precio_con_iva": float(r[3]) if r[3] is not None else None,
                    "stock_cambio_en": str(r[4]) if r[4] else None,
                })
        return out
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _descuentos_azeta(isbns: list[str]) -> dict[str, dict]:
    """El unico coste real que conocemos. Si la tabla no esta, se sigue."""
    if not isbns:
        return {}
    out: dict[str, dict] = {}
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        for i in range(0, len(isbns), 500):
            trozo = isbns[i:i + 500]
            marcas = ", ".join("?" for _ in trozo)
            db.execute_query(cur, f"""
                SELECT isbn, pvp, iva, descuento
                FROM azeta_feed_descuentos
                WHERE isbn IN ({marcas}) AND activo
            """, tuple(trozo))
            for r in cur.fetchall():
                pvp = float(r[1]) if r[1] is not None else None
                iva = float(r[2]) if r[2] is not None else None
                dto = float(r[3]) if r[3] is not None else None
                neto = None
                if pvp and iva is not None and dto is not None:
                    base = pvp / (1 + iva / 100.0)
                    neto = round(base * (1 - dto / 100.0), 2)
                out[str(r[0])] = {"pvp": pvp, "iva": iva,
                                  "descuento_pct": dto, "coste_neto": neto}
        return out
    except Exception:
        return {}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _valorar(fila: dict, est: dict, unidades: int,
             exigir_fresco: bool = False) -> tuple[bool, str | None]:
    """
    Sirve este proveedor para esta linea? Y si no, por que no.

    El corte duro no es el unico criterio posible. Logista puede llevar 89
    horas sin mandar fichero y seguir dentro de sus 5 dias: el panel ya lo
    pinta en retraso, pero comprar a ciegas con un dato de casi cuatro dias
    es una decision de negocio. Con exigir_fresco tambien cae el que este
    en retraso, es decir por encima del 60% de su corte.
    """
    if not est:
        return False, "sin_fichero"
    if not est.get("activo", True):
        return False, "pausado"
    horas, corte = est.get("horas"), est.get("corte_dias")
    if horas is None:
        return False, "sin_fichero"
    if corte and horas >= corte * 24:
        return False, "dato_rancio"
    if exigir_fresco and est.get("estado_fichero") == "retraso":
        return False, "en_retraso"
    if est.get("manda_cantidades") and fila["stock_disponible"] < unidades:
        return False, "cantidad_insuficiente"
    return True, None


def _orden(c: dict, preferencia: list[str]) -> tuple:
    """
    El orden que pide el acta del 26/11/2026:

    1. La preferencia configurada en el panel, si la hay.
    2. Los proveedores directos antes que AZETA, que es la ultima
       alternativa por tener peores condiciones comerciales.
    3. Quien confirma la cantidad antes que quien solo dice tener el libro.
    4. El dato mas fresco. Entre directos esto es lo que decide, porque a
       negocio le da igual cual de ellos salga.
    5. A igualdad, mas stock.

    El 3 va por debajo del 2 a proposito, y tiene coste: AZETA es el unico
    que confirma cantidades de verdad, asi que respetar el acta significa
    comprar casi siempre a quien no las confirma. Es lo que el negocio ha
    decidido y el aviso lo deja escrito en cada linea.
    """
    try:
        pref = preferencia.index(c["proveedor_email"])
    except ValueError:
        pref = len(preferencia)
    return (pref,
            1 if c["proveedor_email"] in ULTIMA_ALTERNATIVA else 0,
            0 if c["cantidad_confirmada"] else 1,
            c["horas"] if c["horas"] is not None else 9e9,
            -c["stock_disponible"])


def elegir(isbn: str, unidades: int = 1, preferencia: list[str] | None = None,
           exigir_fresco: bool = False, estado: dict | None = None,
           filas: dict | None = None, costes: dict | None = None) -> dict:
    """Quien deberia servir este ISBN, y por que no los demas."""
    isbn = str(isbn or "").strip()
    unidades = max(1, int(unidades or 1))
    pref = preferencia if preferencia is not None else PREFERENCIA
    est = estado if estado is not None else _estado_proveedores()
    todas = filas if filas is not None else _filas([isbn])
    costes = costes if costes is not None else _descuentos_azeta([isbn])

    validos, descartados = [], []
    for f in todas.get(isbn, []):
        e = est.get(f["proveedor_email"]) or {}
        ok, motivo = _valorar(f, e, unidades, exigir_fresco)
        c = {
            "proveedor_email": f["proveedor_email"],
            "nombre": e.get("nombre") or f["proveedor_email"],
            "almacen": e.get("almacen"),
            "stock_disponible": f["stock_disponible"],
            "cantidad_confirmada": bool(e.get("manda_cantidades")),
            "horas": e.get("horas"),
            "corte_dias": e.get("corte_dias"),
            "estado_fichero": e.get("estado_fichero"),
            "ultimo_fichero": e.get("ultimo_fichero"),
            "precio_con_iva": f["precio_con_iva"],
        }
        if ok:
            validos.append(c)
        else:
            descartados.append({**c, "motivo": motivo,
                                "motivo_texto": MOTIVOS.get(motivo, motivo)})

    validos.sort(key=lambda c: _orden(c, pref))
    elegido = validos[0] if validos else None

    avisos = []
    if elegido and not elegido["cantidad_confirmada"]:
        avisos.append(
            f"{elegido['nombre']} no manda cantidades: dice tener el libro, "
            f"no cuantos. Las {unidades} unidades no estan confirmadas.")
    if elegido and elegido["estado_fichero"] == "retraso":
        avisos.append(
            f"{elegido['nombre']} va con retraso: su ultimo fichero es de "
            f"hace {elegido['horas']} horas y su corte son "
            f"{elegido['corte_dias']} dias.")
    if costes.get(isbn) and elegido and elegido["proveedor_email"] not in MINIMO_NETO:
        avisos.append(
            "Solo conocemos el coste de AZETA; no se ha podido comparar con "
            "el del proveedor elegido.")

    return {
        "isbn": isbn,
        "unidades": unidades,
        "elegido": elegido,
        "alternativas": validos[1:],
        "descartados": descartados,
        "coste_azeta": costes.get(isbn),
        "avisos": avisos,
        "sin_salida": elegido is None,
    }


def stock_compartido(minimo: int = 3, limit: int = 200) -> dict:
    """
    El trabajo previo que pide el acta: cuantos libros tiene cada numero de
    proveedores, que combinaciones se repiten mas y una muestra de los que
    comparten tres o mas.

    Sirve para calibrar cuanto importa de verdad el orden de prioridad: si
    la mayoria de los libros los tiene uno solo, no hay nada que ordenar.
    Es una consulta pesada, recorre las ~733.000 filas de libros_proveedor,
    asi que no vale para pintarla en bucle.
    """
    minimo = max(2, int(minimo or 3))
    limit = max(1, min(int(limit or 200), 5000))
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        db.execute_query(cur, """
            SELECT n, COUNT(*) FROM (
                SELECT isbn, COUNT(*) AS n
                FROM libros_proveedor WHERE stock_disponible > 0
                GROUP BY isbn) t
            GROUP BY n ORDER BY n
        """)
        reparto = [{"proveedores": int(r[0]), "libros": int(r[1])}
                   for r in cur.fetchall()]
        total = sum(r["libros"] for r in reparto)
        compartidos = sum(r["libros"] for r in reparto
                          if r["proveedores"] >= minimo)

        db.execute_query(cur, f"""
            SELECT combinacion, COUNT(*) FROM (
                SELECT isbn, STRING_AGG(proveedor_email, ', '
                       ORDER BY proveedor_email) AS combinacion,
                       COUNT(*) AS n
                FROM libros_proveedor WHERE stock_disponible > 0
                GROUP BY isbn) t
            WHERE n >= {minimo}
            GROUP BY combinacion ORDER BY 2 DESC LIMIT {limit}
        """)
        combinaciones = [{"proveedores": r[0], "libros": int(r[1])}
                         for r in cur.fetchall()]

        db.execute_query(cur, f"""
            SELECT isbn, STRING_AGG(proveedor_email, ', '
                   ORDER BY proveedor_email), COUNT(*)
            FROM libros_proveedor WHERE stock_disponible > 0
            GROUP BY isbn HAVING COUNT(*) >= {minimo}
            ORDER BY COUNT(*) DESC, isbn LIMIT {limit}
        """)
        muestra = [{"isbn": r[0], "proveedores": r[1], "cuantos": int(r[2])}
                   for r in cur.fetchall()]

        return {
            "generado_en": datetime.now().isoformat(),
            "minimo": minimo,
            "reparto": reparto,
            "totales": {
                "libros_con_stock": total,
                "un_solo_proveedor": next(
                    (r["libros"] for r in reparto if r["proveedores"] == 1), 0),
                f"con_{minimo}_o_mas": compartidos,
                "pct_compartidos": round(compartidos * 100.0 / total, 1)
                if total else 0.0,
            },
            "combinaciones_frecuentes": combinaciones,
            "muestra": muestra,
        }
    finally:
        try:
            conn.close()
        except Exception:
            pass


def matriz_proveedores() -> dict:
    """
    Cuantos titulos tiene cada proveedor en comun con cada otro.

    La diagonal es su catalogo con stock; fuera de ella, los libros que los
    dos tienen a la vez. Es lo que dice de verdad a quien se le puede quitar
    un pedido: dos que comparten mucho compiten por el mismo libro, y uno que
    no comparte con nadie es insustituible y conviene no enfadarlo.

    Pesada -cruza libros_proveedor consigo misma-, pensada para cachear. Los
    pares salen una sola vez, con a < b, y el porcentaje se calcula sobre el
    mas pequeño de los dos: compartir 4.000 titulos significa cosas muy
    distintas segun si el otro tiene 5.000 o 400.000.
    """
    est = _estado_proveedores()
    conn = db.get_connection()
    cur = conn.cursor()
    try:
        db.execute_query(cur, """
            SELECT proveedor_email, COUNT(DISTINCT isbn)
            FROM libros_proveedor WHERE stock_disponible > 0
            GROUP BY proveedor_email ORDER BY 2 DESC
        """)
        propios = [(r[0], int(r[1])) for r in cur.fetchall()]
        total = {e: n for e, n in propios}

        db.execute_query(cur, """
            SELECT a.proveedor_email, b.proveedor_email, COUNT(DISTINCT a.isbn)
            FROM libros_proveedor a
            JOIN libros_proveedor b
              ON a.isbn = b.isbn AND a.proveedor_email < b.proveedor_email
            WHERE a.stock_disponible > 0 AND b.stock_disponible > 0
            GROUP BY 1, 2
        """)
        pares = []
        for a, b, n in cur.fetchall():
            n = int(n)
            menor = min(total.get(a, 0), total.get(b, 0)) or 1
            pares.append({"a": a, "b": b, "libros": n,
                          "pct_del_menor": round(n * 100.0 / menor, 1)})

        return {
            "generado_en": datetime.now().isoformat(),
            "proveedores": [
                {"email": e,
                 "nombre": (est.get(e) or {}).get("nombre") or e.split("@")[0],
                 "libros": n,
                 "activo": (est.get(e) or {}).get("activo", True)}
                for e, n in propios
            ],
            "pares": sorted(pares, key=lambda p: -p["libros"]),
        }
    finally:
        try:
            conn.close()
        except Exception:
            pass


def elegir_lote(lineas: list[dict], preferencia: list[str] | None = None,
                exigir_fresco: bool = False, forzar: bool = False) -> dict:
    """
    Lo mismo para una lista de {isbn, unidades}, agrupando por proveedor.
    Es lo que hace falta para la bolsa: saber que iria a cada uno y si se
    llega a su minimo.
    """
    pedidas = []
    for l in lineas or []:
        i = str(l.get("isbn") or "").strip()
        if i:
            pedidas.append((i, max(1, int(l.get("unidades") or 1))))
    if not pedidas:
        return {"lineas": [], "por_proveedor": [], "sin_salida": [],
                "avisos": ["No se ha pedido ningun ISBN."]}

    isbns = sorted({i for i, _ in pedidas})
    est = _estado_proveedores(forzar=forzar)
    filas = _filas(isbns)
    costes = _descuentos_azeta(isbns)

    resultados, grupos, sin_salida = [], {}, []
    for isbn, uds in pedidas:
        r = elegir(isbn, uds, preferencia=preferencia,
                   exigir_fresco=exigir_fresco, estado=est,
                   filas=filas, costes=costes)
        resultados.append(r)
        if r["elegido"]:
            g = grupos.setdefault(r["elegido"]["proveedor_email"], {
                "proveedor_email": r["elegido"]["proveedor_email"],
                "nombre": r["elegido"]["nombre"],
                "almacen": r["elegido"]["almacen"],
                "lineas": [], "unidades": 0, "importe_pvp": 0.0,
                "coste_neto_conocido": 0.0, "lineas_sin_coste": 0,
            })
            g["lineas"].append({"isbn": isbn, "unidades": uds,
                                "cantidad_confirmada":
                                    r["elegido"]["cantidad_confirmada"],
                                "precio_con_iva":
                                    r["elegido"]["precio_con_iva"]})
            g["unidades"] += uds
            pvp = r["elegido"]["precio_con_iva"]
            if pvp:
                g["importe_pvp"] += pvp * uds
            c = (costes.get(isbn) or {}).get("coste_neto")
            if c and g["proveedor_email"] in MINIMO_NETO:
                g["coste_neto_conocido"] += c * uds
            else:
                g["lineas_sin_coste"] += 1
        else:
            sin_salida.append({"isbn": isbn, "unidades": uds,
                               "descartados": r["descartados"]})

    por_proveedor = []
    for g in grupos.values():
        g["importe_pvp"] = round(g["importe_pvp"], 2)
        g["coste_neto_conocido"] = round(g["coste_neto_conocido"], 2)
        minimo = MINIMO_NETO.get(g["proveedor_email"])
        g["minimo_neto"] = minimo
        if minimo:
            g["llega_al_minimo"] = (
                g["coste_neto_conocido"] >= minimo
                if not g["lineas_sin_coste"] else None)
            g["falta_para_minimo"] = (
                round(max(0.0, minimo - g["coste_neto_conocido"]), 2)
                if not g["lineas_sin_coste"] else None)
        else:
            g["llega_al_minimo"] = None
            g["falta_para_minimo"] = None
        por_proveedor.append(g)
    por_proveedor.sort(key=lambda g: -g["unidades"])

    avisos = []
    if sin_salida:
        avisos.append(f"{len(sin_salida)} ISBN sin ningun proveedor valido.")
    sin_confirmar = sum(1 for r in resultados if r["elegido"]
                        and not r["elegido"]["cantidad_confirmada"])
    if sin_confirmar:
        avisos.append(
            f"{sin_confirmar} lineas van a proveedores que no mandan "
            f"cantidades: la cantidad no esta confirmada.")
    for g in por_proveedor:
        if g["minimo_neto"] and g["llega_al_minimo"] is False:
            avisos.append(
                f"{g['nombre']}: {g['coste_neto_conocido']:.2f} € netos, "
                f"faltan {g['falta_para_minimo']:.2f} € para su minimo de "
                f"{g['minimo_neto']:.2f} €.")
        elif g["minimo_neto"] and g["llega_al_minimo"] is None:
            avisos.append(
                f"{g['nombre']}: no se puede saber si llega a su minimo, "
                f"{g['lineas_sin_coste']} lineas sin coste conocido.")

    return {
        "generado_en": datetime.now().isoformat(),
        "lineas": resultados,
        "por_proveedor": por_proveedor,
        "sin_salida": sin_salida,
        "totales": {
            "isbns": len(isbns),
            "con_proveedor": len(resultados) - len(sin_salida),
            "sin_proveedor": len(sin_salida),
            "proveedores": len(por_proveedor),
            "unidades": sum(g["unidades"] for g in por_proveedor),
        },
        "avisos": avisos,
        "preferencia_aplicada": preferencia if preferencia is not None
        else PREFERENCIA,
    }
