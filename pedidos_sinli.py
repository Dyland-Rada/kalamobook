"""
Arma el fichero de PEDIDO normalizado (documento 55, PEDIDO v07).

Esta es la pieza que nos falta para comprar: 15 de los 16 proveedores
aceptan pedido por este canal, y el único que necesita ademas servicio web
propio es AZETA. Aqui SOLO se construye el fichero y su asunto; no se envia
nada ni se toca la base de datos. Enviar es una decision aparte y cuando
llegue tendra que pasar por el buzon de Server A, que es quien habla con
IE-Fande.

Todo lo que hay aqui sale de la norma de FANDE del 18/12/2024:

  - Fichero plano, campos de longitud fija, un registro por linea,
    terminador CR+LF y juego de caracteres 850 (OEM Multilingual Latin I).
  - Los ficheros llevan DOS cabeceras: primero el registro identificador de
    IE-Fande (80 bytes exactos) y despues el registro de identificacion
    propio del documento. Es el error facil: mandar solo el segundo.
  - Numericos rellenos con ceros por la izquierda. Importes, descuentos y
    porcentajes con DOS DECIMALES IMPLICITOS: 12,45 se escribe 1245.
  - Fechas AAAAMMDD.
  - El asunto del correo tambien va normalizado y se valida antes de
    recoger el fichero, asi que un asunto mal formado tira el envio entero.

Dos cosas quedan marcadas a proposito como pendientes de confirmar contra
un fichero real (los tenemos: entran albaranes todos los dias):

  - El ISBN es un campo de 17 posiciones que la norma describe "con
    guiones". Poner los guiones bien exige la tabla de tramos de la agencia
    del ISBN, que no tenemos. Se escribe el ISBN tal cual nos llega y el
    EAN13 en su campo. Mirar como lo rellenan ellos en sinli_envios antes
    de dar esto por bueno.
  - El numero de registros del identificador de IE-Fande se cuenta aqui
    como lineas de detalle, que es lo que dice la norma ("nos indicara
    cuantos registros de detalle vendran").
"""
import unicodedata
from datetime import date

CODIFICACION = "cp850"
FIN = "\r\n"
DOCUMENTO = "PEDIDO"
VERSION = "07"

# Longitud total de cada registro, para comprobar lo que se escribe. Si una
# linea no mide exactamente esto, el fichero esta mal y no sirve de nada
# mandarlo: el receptor lo parte por posiciones fijas.
LONGITUDES = {"IE": 80, "I": 117, "C": 119, "E": 226, "D": 130, "H": 415, "M": 81}

TIPOS_PEDIDO = {"N", "F", "D", "O"}


class PedidoInvalido(ValueError):
    pass


def _limpiar(texto) -> str:
    """Deja el texto en algo que el 850 pueda escribir."""
    if texto is None:
        return ""
    s = str(texto).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    try:
        s.encode(CODIFICACION)
        return s
    except UnicodeEncodeError:
        pass
    salida = []
    for ch in s:
        try:
            ch.encode(CODIFICACION)
            salida.append(ch)
        except UnicodeEncodeError:
            base = unicodedata.normalize("NFKD", ch)
            base = "".join(c for c in base if not unicodedata.combining(c))
            try:
                base.encode(CODIFICACION)
                salida.append(base)
            except UnicodeEncodeError:
                salida.append(" ")
    return "".join(salida)


def a(valor, largo: int) -> str:
    """Alfanumerico: a la izquierda, relleno con espacios, truncado si sobra."""
    return _limpiar(valor)[:largo].ljust(largo)


def n(valor, largo: int) -> str:
    """Numerico: ceros por la izquierda."""
    if valor in (None, ""):
        entero = 0
    else:
        try:
            entero = int(valor)
        except (TypeError, ValueError):
            raise PedidoInvalido(f"'{valor}' no es un numero")
    if entero < 0:
        raise PedidoInvalido(f"numero negativo no soportado: {entero}")
    texto = str(entero)
    if len(texto) > largo:
        raise PedidoInvalido(f"{entero} no cabe en {largo} posiciones")
    return texto.zfill(largo)


def importe(valor, largo: int) -> str:
    """Importe con dos decimales implicitos: 12,45 -> '0000001245'."""
    if valor in (None, ""):
        return "0".zfill(largo)
    try:
        centimos = int(round(float(valor) * 100))
    except (TypeError, ValueError):
        raise PedidoInvalido(f"'{valor}' no es un importe")
    return n(centimos, largo)


def fecha(valor, obligatoria: bool = False) -> str:
    """AAAAMMDD. Vacia son ocho espacios, salvo que sea obligatoria."""
    if not valor:
        if obligatoria:
            raise PedidoInvalido("falta una fecha obligatoria")
        return " " * 8
    if isinstance(valor, date):
        return valor.strftime("%Y%m%d")
    s = str(valor).strip()
    if len(s) == 10 and s[4] == "-":
        return s.replace("-", "")
    if len(s) == 8 and s.isdigit():
        return s
    raise PedidoInvalido(f"fecha no reconocida: {valor!r}")


def sn(valor, defecto: str = "N") -> str:
    """Los campos S/N de la norma."""
    if valor in (None, ""):
        return defecto
    if isinstance(valor, bool):
        return "S" if valor else "N"
    v = str(valor).strip().upper()[:1]
    return v if v in ("S", "N") else defecto


def _ean(valor, addendum=None) -> str:
    """EAN de 18: trece digitos mas cinco de addendum a la derecha."""
    base = "".join(c for c in str(valor or "") if c.isdigit())[:13]
    add = "".join(c for c in str(addendum or "") if c.isdigit())[:5]
    return base.ljust(13) + add.rjust(5)


def registro_iefande(emisor: str, destino: str, lineas_detalle: int,
                     transmision: int, usuario_emisor: str = "",
                     usuario_destino: str = "", texto_libre: str = "") -> str:
    """El identificador de IE-Fande, 80 bytes. Va SIEMPRE el primero."""
    return (
        "I"
        + "N"
        + a(DOCUMENTO, 6)
        + a(VERSION, 2)
        + a(emisor, 8)
        + a(destino, 8)
        + n(lineas_detalle, 5)
        + n(transmision, 7)
        + a(usuario_emisor, 15)
        + a(usuario_destino, 15)
        + a(texto_libre, 7)
        + "FANDE"
    )


def registro_identificacion(email_origen: str, email_destino: str,
                            transmision: int) -> str:
    """El registro 'I' propio del documento."""
    return (
        "I"
        + a(email_origen, 50)
        + a(email_destino, 50)
        + a(DOCUMENTO, 6)
        + a(VERSION, 2)
        + n(transmision, 8)
    )


def registro_cabecera(cliente: str, proveedor: str, codigo_pedido: str,
                      fecha_pedido=None, tipo_pedido: str = "N",
                      moneda: str = "E", bajo_demanda=False,
                      entrega_solicitada=None, entrega_maxima=None,
                      caduca=False) -> str:
    tipo = (tipo_pedido or "N").strip().upper()[:1]
    if tipo not in TIPOS_PEDIDO:
        raise PedidoInvalido(f"tipo de pedido '{tipo_pedido}' no valido")
    if not str(codigo_pedido or "").strip():
        raise PedidoInvalido("el pedido necesita codigo")
    return (
        "C"
        + a(cliente, 40)
        + a(proveedor, 40)
        + fecha(fecha_pedido or date.today(), obligatoria=True)
        + a(codigo_pedido, 10)
        + tipo
        + a(moneda or "E", 1)
        + sn(bajo_demanda)
        + fecha(entrega_solicitada)
        + fecha(entrega_maxima)
        + sn(caduca)
    )


def registro_entrega(nombre: str, direccion: str, codigo_postal: str,
                     localidad: str, provincia: str) -> str:
    """Registro 'E': solo si la mercancia va a una direccion distinta."""
    return ("E" + a(nombre, 50) + a(direccion, 80) + a(codigo_postal, 5)
            + a(localidad, 50) + a(provincia, 40))


def registro_detalle(linea: dict, codigo_pedido: str) -> str:
    """
    Registro 'D'. De `linea` usa:
      isbn, ean, addendum, referencia, titulo, cantidad, precio_con_iva,
      quiere_pendientes (S/N), origen ('N' reposicion | 'C' de cliente),
      gastos_envio (S/N, urgente 24h)
    """
    cantidad = linea.get("cantidad")
    if not cantidad or int(cantidad) <= 0:
        raise PedidoInvalido(f"cantidad invalida en {linea.get('isbn')!r}")
    origen = str(linea.get("origen") or "N").strip().upper()[:1]
    if origen not in ("N", "C", ""):
        origen = "N"
    return (
        "D"
        + a(linea.get("isbn"), 17)
        + _ean(linea.get("ean") or linea.get("isbn"), linea.get("addendum"))
        + a(linea.get("referencia"), 15)
        + a(linea.get("titulo"), 50)
        + n(cantidad, 6)
        + importe(linea.get("precio_con_iva"), 10)
        + sn(linea.get("quiere_pendientes"), "N")
        + (origen or "N")
        + sn(linea.get("gastos_envio"), "N")
        + a(codigo_pedido, 10)
    )


def registro_dropshipping(envio: dict) -> str:
    """
    Registro 'H': entrega directa al cliente final en nombre de la libreria.

    HOY NO SE USA. Kalamo decidio el 07/12/2026 que nada va por
    dropshipping: todo se sirve desde Burriana. Se deja escrito porque la
    norma lo contempla y la decision puede volver, pero `construir` solo lo
    añade si alguien le pasa `pedido["dropshipping"]`, y nadie lo hace.
    """
    return (
        "H"
        + a(envio.get("destino") or "particular", 50)
        + a(envio.get("nombre"), 50)
        + a(envio.get("prefijo") or "+34", 4)
        + a("".join(c for c in str(envio.get("telefono") or "") if c.isdigit()), 9)
        + a(envio.get("direccion"), 80)
        + a(envio.get("email"), 40)
        + a(envio.get("codigo_postal"), 11)
        + a(envio.get("localidad"), 50)
        + a(envio.get("provincia"), 40)
        + a(envio.get("pais") or "ESPANA", 40)
        + a(envio.get("iso_pais") or "ES", 2)
        + a(envio.get("observaciones") or "Dropshipping", 38)
    )


def registro_mensaje(texto: str) -> str:
    """Registro 'M': texto libre, para cuando falta el identificador."""
    return "M" + a(texto, 80)


def _comprobar(lineas: list[str]) -> None:
    """Ninguna linea puede medir algo distinto de lo que manda la norma."""
    for i, linea in enumerate(lineas):
        clave = "IE" if i == 0 else linea[:1]
        esperado = LONGITUDES.get(clave)
        if esperado and len(linea) != esperado:
            raise PedidoInvalido(
                f"linea {i + 1} ({clave}) mide {len(linea)} y debe medir {esperado}")


def construir(pedido: dict, lineas: list[dict], emisor: dict,
              destino: dict, transmision: int = 1) -> dict:
    """
    Devuelve el fichero listo para mandar.

    `emisor` y `destino`: {"codigo_sinli", "email", "nombre"}.
    `pedido`: {"codigo", "fecha", "tipo", "moneda", "bajo_demanda",
               "entrega_solicitada", "entrega_maxima", "caduca",
               "entrega": {...}, "dropshipping": {...}, "mensaje": "..."}
    """
    if not lineas:
        raise PedidoInvalido("un pedido sin lineas no se manda")
    for quien, datos in (("emisor", emisor), ("destino", destino)):
        if not str(datos.get("codigo_sinli") or "").strip():
            raise PedidoInvalido(f"falta el codigo SINLI del {quien}")

    codigo = str(pedido.get("codigo") or "").strip()
    registros = [
        registro_iefande(
            emisor["codigo_sinli"], destino["codigo_sinli"],
            len(lineas), transmision,
            emisor.get("usuario_local", ""), destino.get("usuario_local", "")),
        registro_identificacion(
            emisor.get("email", ""), destino.get("email", ""), transmision),
        registro_cabecera(
            emisor.get("nombre", ""), destino.get("nombre", ""), codigo,
            pedido.get("fecha"), pedido.get("tipo", "N"),
            pedido.get("moneda", "E"), pedido.get("bajo_demanda"),
            pedido.get("entrega_solicitada"), pedido.get("entrega_maxima"),
            pedido.get("caduca")),
    ]
    if pedido.get("entrega"):
        e = pedido["entrega"]
        registros.append(registro_entrega(
            e.get("nombre"), e.get("direccion"), e.get("codigo_postal"),
            e.get("localidad"), e.get("provincia")))
    for linea in lineas:
        registros.append(registro_detalle(linea, codigo))
    if pedido.get("dropshipping"):
        registros.append(registro_dropshipping(pedido["dropshipping"]))
    if pedido.get("mensaje"):
        registros.append(registro_mensaje(pedido["mensaje"]))

    _comprobar(registros)
    texto = FIN.join(registros) + FIN
    return {
        "asunto": asunto(emisor["codigo_sinli"], destino["codigo_sinli"]),
        "nombre_fichero": nombre_fichero(transmision),
        "contenido": texto,
        "bytes": texto.encode(CODIFICACION, "replace"),
        "codificacion": CODIFICACION,
        "registros": len(registros),
        "lineas_detalle": len(lineas),
        "unidades": sum(int(l.get("cantidad") or 0) for l in lineas),
    }


def asunto(emisor: str, destino: str) -> str:
    """ESFANDE + emisor + ESFANDE + destino + documento + version + FANDE."""
    return ("ESFANDE" + a(emisor, 8) + "ESFANDE" + a(destino, 8)
            + a(DOCUMENTO, 6) + a(VERSION, 2) + "FANDE")


def nombre_fichero(transmision: int) -> str:
    """Ocho caracteres como mucho, y sin significado, que pide la norma."""
    return "P" + n(transmision, 7) + ".TXT"
