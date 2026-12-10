"""
El servicio web de AZETA: consultar stock, pedir y anular.

AZETA es el unico proveedor que no se pide por SINLI, y tiene DOS formas de
pedido que no son intercambiables:

  - `pedido`            a nuestro almacen de Burriana. Admite dejar
                        pendientes y reservar. **ES LA QUE SE USA.**
  - `pedidoDropShipping` AZETA sirve directamente al cliente final. CERRADA
                        por decision de Kalamo del 07/12/2026; sigue
                        implementada pero hay que abrirla a proposito.

Hay un tercero, `stock`, que vale oro: la columna stock_disponible de AZETA
en libros_proveedor esta VACIA porque su fichero de stock llega por CSV y
hoy no lo rellena nadie. Con este servicio se le puede preguntar en vivo.

CUIDADO CON modo_pruebas, QUE NO ES SIMETRICO. Los dos esquemas lo traen
con valores por defecto OPUESTOS:

    pedidoDropShipping  ->  default "S"   (si no lo mandas, es prueba)
    pedido              ->  default "N"   (si no lo mandas, ES UN PEDIDO REAL)

Es decir: olvidarse del campo en `pedido` compra de verdad. Aqui se manda
SIEMPRE y explicito, y ademas un pedido real necesita que alguien haya
puesto AZETA_WS_REAL=1 en el entorno. Dos cerrojos, porque equivocarse
cuesta dinero y hay que anular por telefono.

EL PDF DEL PROGRAMADOR (2020) ESTA DESFASADO; manda el XSD, que es lo que
valida AZETA. Diferencias comprobadas el 07/12/2026 contra los esquemas
publicados:

  - borrarPedido pide `codigo_pedido`, no `cod_pedido` como dice el PDF.
  - En dropshipping el campo del numero de pedido propio es `pedido_cliente`,
    no `num_pedido` como aparece en el ejemplo del PDF.
  - `cliente_email` es OBLIGATORIO en el esquema; el PDF lo da por opcional.
  - `pedir_reservar` no es S/N sino P (pedir) o R (reservar).
  - El esquema de dropshipping admite hoy catorce campos que el PDF no
    menciona: fecha_servicio, cliente_pais, observaciones_pedido,
    gastos_envio, pvp_cobrado, mensaje_regalo y demas.

No toca la base de datos ni decide a quien comprar; eso es de
seleccion_proveedor. Aqui solo se habla con AZETA.
"""
import os
import urllib.error
import urllib.request
import uuid
from xml.etree import ElementTree
from xml.sax.saxutils import escape

BASE = os.environ.get(
    "AZETA_WS_BASE",
    "https://www.azetadistribuciones.es/html/servicios_web/rest/index.php")
# Son las mismas con las que se entra a su web (AZETA_USER/AZETA_PASS, que ya
# usa el fetcher de stock). AZETA_WS_* solo si algun dia fueran distintas.
USUARIO = os.environ.get("AZETA_WS_USUARIO") or os.environ.get("AZETA_USER", "")
PASSWORD = os.environ.get("AZETA_WS_PASSWORD") or os.environ.get("AZETA_PASS", "")
# Lo asigna AZETA; sirve para que sepan por donde les entra el pedido.
ORIGEN = os.environ.get("AZETA_WS_ORIGEN", "")
TIMEOUT_S = int(os.environ.get("AZETA_WS_TIMEOUT", "45"))

# El cerrojo. Sin esto no sale ni un pedido de verdad por mucho que se pida.
REAL_PERMITIDO = os.environ.get("AZETA_WS_REAL", "") == "1"

# KALAMO DECIDIO EL 07/12/2026 QUE NO SE USA DROPSHIPPING: todo va a
# nuestro almacen de Burriana. El servicio sigue implementado porque esta
# hecho y porque la decision puede volver, pero esta cerrado para que nadie
# lo llame por descuido. Abrirlo es poner AZETA_WS_DROPSHIPPING=1.
#
# No es una preferencia de forma: cambia como funciona el negocio. El
# dropshipping no deja pendientes, asi que un libro que AZETA no tenga se
# cae del pedido y el cliente se queda sin el. Con la bolsa, el pendiente
# se guarda y se sirve despues.
DROPSHIPPING_PERMITIDO = os.environ.get("AZETA_WS_DROPSHIPPING", "") == "1"

# Anexo de la guia. El -8 no es un fallo: es el acuse de que iba en pruebas.
ERRORES = {
    "-1": "XML incorrecto o mal formado",
    "-2": "Los datos no cumplen el esquema",
    "-3": "Usuario no identificado",
    "-4": "Error interno de AZETA",
    "-5": "Codigo postal al que AZETA no envia (o metodo no permitido)",
    "-6": "Pedido anulado: no se pudo reservar todo",
    "-7": "El pedido no tiene ninguna reserva, no se ha creado",
    "-8": "Modo pruebas: no se ha registrado el pedido",
}
ERRORES_LINEA = {"-1": "Articulo no encontrado", "-2": "Antigua edicion"}
ERRORES_BORRAR = {
    "OK": "Pedido eliminado",
    "-1": "El pedido no existe o no es de este usuario",
    "-2": "Pedido en preparacion, ya no se puede borrar",
    "-3": "Error en el XML de la llamada",
    "-4": "Usuario no reconocido",
}


class AzetaError(RuntimeError):
    pass


def _credenciales() -> tuple[str, str]:
    if not USUARIO or not PASSWORD:
        raise AzetaError(
            "Faltan AZETA_WS_USUARIO y AZETA_WS_PASSWORD. Son las mismas con"
            " las que se entra a la web de AZETA; hay que pedirselas a ellos"
            " si no se tienen.")
    return USUARIO, PASSWORD


def _c(etiqueta: str, valor) -> str:
    """Un campo. Se escapa siempre: los titulos traen & y comillas."""
    if valor is None or valor == "":
        return ""
    return f"<{etiqueta}>{escape(str(valor))}</{etiqueta}>"


def _sn(valor, defecto: str = "N") -> str:
    if valor in (None, ""):
        return defecto
    if isinstance(valor, bool):
        return "S" if valor else "N"
    v = str(valor).strip().upper()[:1]
    return v if v in ("S", "N") else defecto


def _ean(valor) -> str:
    """El esquema exige exactamente 13 digitos."""
    s = "".join(c for c in str(valor or "") if c.isdigit())
    if len(s) != 13:
        raise AzetaError(f"'{valor}' no es un EAN de 13 digitos")
    return s


def _post(servicio: str, xml: str) -> str:
    """multipart/form-data con un unico campo 'xml', como pide la guia."""
    limite = "----kalamo" + uuid.uuid4().hex
    cuerpo = (
        f"--{limite}\r\n"
        'Content-Disposition: form-data; name="xml"\r\n\r\n'
        f"{xml}\r\n"
        f"--{limite}--\r\n"
    ).encode("utf-8")
    url = f"{BASE}?service={servicio}&format=xml"
    req = urllib.request.Request(url, data=cuerpo, headers={
        "Content-Type": f"multipart/form-data; boundary={limite}",
        "Accept": "application/xml",
        # Sin esto su Cloudflare contesta 403 (error 1010) a todo.
        "User-Agent": "KalamoERP/1.0 (+https://kalamobooks.com)",
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise AzetaError(f"HTTP {e.code} de AZETA en {servicio}") from e
    except urllib.error.URLError as e:
        raise AzetaError(f"No se llega a AZETA: {e.reason}") from e


def _nodo(elem) -> dict:
    """Los hijos directos de un nodo, en texto. Sin suponer nombres."""
    return {h.tag: (h.text or "").strip() for h in elem}


def _leer(texto: str) -> ElementTree.Element:
    try:
        return ElementTree.fromstring(texto)
    except ElementTree.ParseError as e:
        raise AzetaError(f"AZETA no ha devuelto XML: {texto[:200]}") from e


def _resultado(raiz, etiqueta_linea: str = "linea_pedido") -> dict:
    cab = {h.tag: (h.text or "").strip()
           for h in raiz if h.tag != etiqueta_linea}
    codigo = cab.get("codigo_error") or ""
    lineas = []
    for l in raiz.findall(etiqueta_linea):
        d = _nodo(l)
        ce = d.get("codigo_error") or ""
        if ce:
            d["error_explicado"] = ERRORES_LINEA.get(ce, d.get(
                "descripcion_error") or ce)
        lineas.append(d)
    return {
        "codigo_error": codigo,
        "descripcion_error": cab.get("descripcion_error") or "",
        "error_explicado": ERRORES.get(codigo, "") if codigo else "",
        "registrado": codigo == "",
        "era_prueba": codigo == "-8",
        "pedido_azeta": cab.get("pedido_azeta") or "",
        "gastos_envio": cab.get("gastos_envio") or "",
        "lineas": lineas,
    }


def consultar_stock(eans: list[str]) -> dict:
    """
    Que tiene AZETA, preguntado en vivo.

    Es la via para enterarse: su stock no llega por el fichero diario como
    el de los demas, asi que en libros_proveedor esta vacio.
    """
    usuario, password = _credenciales()
    if not eans:
        return {"consultados": 0, "articulos": []}
    cuerpo = "".join(_c("ean", _ean(e)) for e in eans)
    xml = ('<?xml version="1.0" encoding="UTF-8"?><stock>'
           + _c("usuario", usuario) + _c("password", password)
           + cuerpo + "</stock>")
    raiz = _leer(_post("stock", xml))
    arts = [_nodo(n) for n in raiz if len(n)]
    if not arts:
        arts = [_nodo(raiz)]
    return {"consultados": len(eans), "articulos": arts,
            "codigo_error": (raiz.findtext("codigo_error") or "").strip()}


def _comprobar_real(modo_pruebas: bool) -> str:
    if modo_pruebas:
        return "S"
    if not REAL_PERMITIDO:
        raise AzetaError(
            "Pedido real pedido pero AZETA_WS_REAL no esta a 1. Es a"
            " proposito: un pedido real solo se anula por telefono y solo"
            " hasta que empiezan a prepararlo.")
    return "N"


def pedido(lineas: list[dict], numero_transaccion: str,
           forzar_envio: bool = False, modo_pruebas: bool = True,
           dejar_pendientes: bool = True, reservar: bool = True,
           reservar_completo: bool = False) -> dict:
    """
    El pedido normal, a nuestro almacen.

    `lineas`: [{"ean", "cantidad", "id"}]. El `id` identifica la linea en la
    respuesta y hace falta de verdad: en un mismo pedido puede ir dos veces
    el mismo EAN y si no, no se sabe cual contesto que.

    `reservar`: True pide a AZETA que ademas reserve el stock, con lo que se
    compromete a servirlo (la guia lo llama 'R'); False solo pide ('P').
    """
    usuario, password = _credenciales()
    if not lineas:
        raise AzetaError("un pedido sin lineas no se manda")
    if not str(numero_transaccion or "").strip():
        raise AzetaError("el pedido necesita numero_transaccion")
    pruebas = _comprobar_real(modo_pruebas)

    detalle = []
    for i, l in enumerate(lineas, start=1):
        cantidad = int(l.get("cantidad") or 0)
        if cantidad <= 0:
            raise AzetaError(f"cantidad invalida en {l.get('ean')!r}")
        detalle.append(
            "<linea_pedido>"
            + _c("ean", _ean(l.get("ean")))
            + _c("cantidad", cantidad)
            + _c("dejar_pendientes", _sn(l.get("dejar_pendientes"),
                                         "S" if dejar_pendientes else "N"))
            + _c("pedir_reservar", "R" if reservar else "P")
            + _c("reservar_completo", _sn(l.get("reservar_completo"),
                                          "S" if reservar_completo else "N"))
            + _c("id_linea_pedido", l.get("id") or i)
            + "</linea_pedido>")

    xml = ('<?xml version="1.0" encoding="UTF-8"?><pedido>'
           + _c("usuario", usuario) + _c("password", password)
           + _c("origen", ORIGEN)
           + _c("numero_transaccion", numero_transaccion)
           + _c("forzar_envio", "S" if forzar_envio else "N")
           + _c("modo_pruebas", pruebas)
           + "<detalle_pedido>" + "".join(detalle) + "</detalle_pedido>"
           + "</pedido>")
    r = _resultado(_leer(_post("pedido", xml)))
    # La guia dice que una prueba vuelve con -8. No es verdad (10/12/2026):
    # vuelve como una real, con reservas y precios, pero sin pedido_azeta y
    # sin registrar nada. Lo que manda es lo que se pidio, no el codigo.
    r["modo_pruebas"] = pruebas == "S"
    r["era_prueba"] = pruebas == "S"
    r["registrado"] = pruebas == "N" and r["codigo_error"] == ""
    r["numero_transaccion"] = numero_transaccion
    return r


def pedido_dropshipping(cliente: dict, lineas: list[dict],
                        pedido_cliente: str | None = None,
                        modo_pruebas: bool = True,
                        reservar_completo: bool = False,
                        observaciones: str = "") -> dict:
    """
    AZETA sirve al cliente final en nuestro nombre.

    OJO: esta modalidad NO DEJA PENDIENTES. Lo que AZETA no pueda reservar
    se cae del pedido sin avisar mas que en la respuesta, asi que conviene
    llamar primero en pruebas, mirar `reservados` de cada linea y solo
    entonces confirmar.

    `cliente` necesita nombre, direccion, codigo_postal, localidad, telefono
    y email: los seis son obligatorios en el esquema, aunque el PDF diga que
    el email no lo es.

    CERRADO desde el 07/12/2026 por decision de Kalamo. Ver
    DROPSHIPPING_PERMITIDO.
    """
    if not DROPSHIPPING_PERMITIDO:
        raise AzetaError(
            "El dropshipping esta cerrado: Kalamo decidio el 07/12/2026 que"
            " todo se sirve desde Burriana. Para reabrirlo hace falta"
            " AZETA_WS_DROPSHIPPING=1, y antes una decision de negocio, no"
            " un cambio de configuracion.")
    usuario, password = _credenciales()
    if not lineas:
        raise AzetaError("un pedido sin lineas no se manda")
    faltan = [k for k in ("nombre", "direccion", "codigo_postal",
                          "localidad", "telefono", "email")
              if not str(cliente.get(k) or "").strip()]
    if faltan:
        raise AzetaError("faltan datos del cliente final: " + ", ".join(faltan))
    pruebas = _comprobar_real(modo_pruebas)

    detalle = []
    for l in lineas:
        cantidad = int(l.get("cantidad") or 0)
        if cantidad <= 0:
            raise AzetaError(f"cantidad invalida en {l.get('ean')!r}")
        detalle.append(
            "<linea_pedido>"
            + _c("ean", _ean(l.get("ean")))
            + _c("cantidad", cantidad)
            + _c("pvp", l.get("pvp"))
            + _c("reservar_completo", _sn(l.get("reservar_completo"), "N"))
            + "</linea_pedido>")

    xml = ('<?xml version="1.0" encoding="UTF-8"?><pedidoDropShipping>'
           + _c("usuario", usuario) + _c("password", password)
           + _c("origen", ORIGEN)
           + _c("pedido_cliente", pedido_cliente)
           + _c("cliente_nombre", cliente.get("nombre"))
           + _c("cliente_direccion", cliente.get("direccion"))
           + _c("cliente_codigo_postal", cliente.get("codigo_postal"))
           + _c("cliente_localidad", cliente.get("localidad"))
           + _c("cliente_telefono", cliente.get("telefono"))
           + _c("cliente_email", cliente.get("email"))
           + _c("cliente_pais", cliente.get("pais"))
           + _c("observaciones_pedido", observaciones)
           + _c("reservar_completo", "S" if reservar_completo else "N")
           + _c("modo_pruebas", pruebas)
           + "<detalle_pedido>" + "".join(detalle) + "</detalle_pedido>"
           + "</pedidoDropShipping>")
    r = _resultado(_leer(_post("pedidoDropShipping", xml)))
    r["modo_pruebas"] = pruebas == "S"
    r["pedido_cliente"] = pedido_cliente or ""
    return r


def anular_pedido(codigo_pedido: str) -> dict:
    """
    Borra un pedido en AZETA, si aun no ha entrado en preparacion.

    El campo es `codigo_pedido`, que es lo que dice el esquema; el PDF lo
    llama `cod_pedido` y con ese nombre lo rechaza la validacion.
    """
    usuario, password = _credenciales()
    if not str(codigo_pedido or "").strip():
        raise AzetaError("hay que decir que pedido se anula")
    xml = ('<?xml version="1.0" encoding="UTF-8"?><borrarPedido>'
           + _c("usuario", usuario) + _c("password", password)
           + _c("codigo_pedido", codigo_pedido) + "</borrarPedido>")
    raiz = _leer(_post("borrarPedido", xml))
    codigo = (raiz.findtext("codigo_error") or "").strip()
    return {
        "codigo_error": codigo,
        "descripcion_error": (raiz.findtext("descripcion_error") or "").strip(),
        "error_explicado": ERRORES_BORRAR.get(codigo, ""),
        "anulado": codigo.upper() == "OK",
        "codigo_pedido": codigo_pedido,
    }


def configurado() -> dict:
    """Si se puede hablar con AZETA y en que modo, sin llamar a nadie."""
    return {
        "credenciales": bool(USUARIO and PASSWORD),
        "origen": ORIGEN or "(sin asignar)",
        "pedidos_reales_permitidos": REAL_PERMITIDO,
        "dropshipping": "cerrado por decision de Kalamo (07/12/2026)"
                        if not DROPSHIPPING_PERMITIDO else "abierto",
        "via": "pedido a almacen (Burriana)",
        "base": BASE,
    }
