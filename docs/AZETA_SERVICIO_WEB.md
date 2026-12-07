# El servicio web de AZETA

Modulo: `azeta_pedidos.py`. Endpoints: `/api/v1/azeta/ws/...`.

AZETA es el unico proveedor que no se pide por SINLI. Tiene cuatro
servicios y los cuatro se llaman igual: POST a
`.../rest/index.php?service=NOMBRE&format=xml`, con el XML en un campo de
formulario llamado `xml`.

| Servicio | Para que |
|---|---|
| `stock` | Preguntar en vivo que tienen, por EAN |
| `pedido` | Pedido normal, a nuestro almacen |
| `pedidoDropShipping` | AZETA sirve al cliente final en nuestro nombre |
| `borrarPedido` | Anular, solo hasta que entra en preparacion |

Los esquemas estan copiados en `docs/azeta_ws/` para no depender de que su
web siga en pie.

## Lo que hay que mirar antes de tocar nada

**`modo_pruebas` no es simetrico, y ahi se pierde dinero.**

```
pedidoDropShipping   default "S"   si falta, es una prueba
pedido               default "N"   si falta, ES UN PEDIDO REAL
```

Por eso el modulo lo manda siempre explicito y, ademas, un pedido real
exige `AZETA_WS_REAL=1` en el entorno. Un pedido real solo se anula por
telefono y solo hasta que empiezan a prepararlo.

**El dropshipping no deja pendientes.** Lo que AZETA no pueda reservar se
cae del pedido. Su propia guia recomienda llamar primero en pruebas, mirar
el campo `reservados` de cada linea y solo entonces confirmar.

**El `stock` tapa un agujero que tenemos.** La columna `stock_disponible`
de AZETA en `libros_proveedor` esta vacia porque su stock llega por un CSV
que hoy no rellena nadie (ver `AZETA_FETCHER.md`). Este servicio es la via
para saber que tienen.

**Cuando un ISBN esta obsoleto, lo dicen.** Una linea con `codigo_error`
`-2` trae `ean_nueva_edicion` con el EAN que lo sustituye. Es informacion
util para el catalogo, no solo para el pedido.

## El PDF del programador (2020) esta desfasado

Manda el XSD, que es lo que valida AZETA. Comprobado el 07/12/2026:

- `borrarPedido` pide `codigo_pedido`; el PDF lo llama `cod_pedido`.
- En dropshipping el numero de pedido propio es `pedido_cliente`; el
  ejemplo del PDF escribe `num_pedido`.
- `cliente_email` es obligatorio en el esquema; el PDF lo da por opcional.
- `pedir_reservar` no es S/N sino **P** (pedir) o **R** (reservar).
- `pedido` exige `numero_transaccion`, que el PDF no menciona.
- El esquema de dropshipping admite hoy catorce campos que el PDF no
  recoge: `fecha_servicio`, `cliente_pais`, `observaciones_pedido`,
  `gastos_envio`, `pvp_cobrado`, `mensaje_regalo` y demas.

## Lo que falta para usarlo

1. **Usuario y contrasena.** Son los mismos con los que se entra a la web
   de AZETA. Hay que pedirselos a ellos. Van en `AZETA_WS_USUARIO` y
   `AZETA_WS_PASSWORD`.
2. **El codigo de `origen`**, que lo asigna AZETA y sirve para que sepan
   por donde les entra el pedido. `AZETA_WS_ORIGEN`.
3. **Decidir dropshipping o bolsa**, que es decision de negocio y cambia el
   servicio al que se llama, no solo un parametro.

Con 1 y 2 se puede probar entero en modo pruebas sin comprar nada.
