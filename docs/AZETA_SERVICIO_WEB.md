# El servicio web de AZETA

Modulo: `azeta_pedidos.py`. Endpoints: `/api/v1/azeta/ws/...`.

AZETA es el unico proveedor que no se pide por SINLI. Tiene cuatro
servicios y los cuatro se llaman igual: POST a
`.../rest/index.php?service=NOMBRE&format=xml`, con el XML en un campo de
formulario llamado `xml`.

| Servicio | Para que |
|---|---|
| `stock` | Preguntar en vivo que tienen, por EAN |
| `pedido` | Pedido normal, a nuestro almacen. **Es la que se usa** |
| `pedidoDropShipping` | AZETA sirve al cliente final. **Cerrada** (ver abajo) |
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

**El dropshipping esta cerrado.** Kalamo decidio el 07/12/2026 que nada va
por dropshipping: todo se sirve desde Burriana. El codigo sigue ahi, pero
`pedido_dropshipping()` falla salvo que alguien ponga
`AZETA_WS_DROPSHIPPING=1`, y eso debe ser una decision de negocio.

No era una preferencia de forma. El dropshipping **no deja pendientes**: lo
que AZETA no pueda reservar se cae del pedido y el cliente se queda sin el
libro. Con el pedido a almacen, el pendiente se guarda y se sirve despues.
Lo mismo vale para SINLI: el registro `H` de la norma, que lleva dentro los
datos del cliente final, no se usa nunca.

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

Con esos dos se puede probar entero en modo pruebas sin comprar nada.

## Lo que abre la decision de servir desde Burriana

Al quedarse con la bolsa, los **pendientes** pasan a ser el mecanismo
normal y no un caso raro. Eso hace falta de verdad y hoy no existe:

- **Decidir, proveedor a proveedor, si se dejan pendientes o se anulan.**
  El documento 09 propone pedir sin pendientes a AZETA, Disbook, Anaya y
  Penguin. Es el campo `dejar_pendientes` en AZETA y `quiere_pendientes`
  por linea en SINLI, que hoy va a "N" para todos.
- **Guardar las lineas de los albaranes y las facturas que ya entran.**
  Sin eso no se puede saber que se ha servido y que queda pendiente. Hoy
  de un `ENVIO` solo queda el apunte en `sinli_auditoria`.
- **El minimo de 150 EUR netos de AZETA empieza a importar**, y con el los
  4,50 EUR de forzar envio por debajo.
