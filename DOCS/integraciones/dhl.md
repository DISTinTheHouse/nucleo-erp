# DHL: rastreo de envíos (EC-1120)

Rastreo **informativo** de los envíos de venta por paquetería DHL (`wms.Despacho` con
`tipo_envio = PAQUETERIA` y `paqueteria = DHL`). No marca el envío como entregado: eso
sigue siendo `POST /api/v1/wms/despachos/{id}/entregar/`.

- API: DHL **Shipment Tracking – Unified** v1.5.8 (developer.dhl.com).
  `GET https://api-eu.dhl.com/track/shipments?trackingNumber=<guía>&language=es`, header
  `DHL-API-Key`. `trackingNumber` es **un solo valor**: una llamada por guía.
- Código: `wms/services/rastreo/` (`dhl.py` cliente, `service.py` orquestación,
  `base.py` contrato común, `exceptions.py`). Modelos `RastreoGuia` (`rastreo_guias`) y
  `CuotaRastreo` (`rastreo_cuotas`) en `wms/models.py`.

## Configuración

| Variable | Default | Uso |
|---|---|---|
| `DHL_API_KEY` | vacía | Key global (una sola cuenta). Vacía: el endpoint responde "no configurado". |
| `DHL_BASE_URL` | `https://api-eu.dhl.com/track/shipments` | **URL completa del endpoint**, con `/track/shipments`; se usa tal cual (sin la `/` final). Sandbox: `https://api-sandbox.dhl.com/track/shipments`. |
| `DHL_TIMEOUT` | `2` | Tope total en segundos por llamada (conectar + headers + cuerpo). Corto a propósito (ver abajo). |
| `DHL_IDIOMA` | `es` | Parámetro `language`. DHL lo toma como preferencia. `RastreoGuia.idioma` guarda el header `Content-Language` tal cual lo manda DHL, que puede no ser el idioma real del texto (en vivo, `en` con descripciones en español); no se expone en la API. |
| `DHL_PAIS_ORIGEN` | `MX` | País de origen (ISO 3166-1 alfa-2): se manda como `originCountryCode` y es el único país cuyos envíos se aceptan (ver "Coincidencia de la guía"). |
| `DHL_LIMITE_DIARIO` | `250` | Tope de llamadas por día (UTC). |
| `DHL_INTERVALO_SEGUNDOS` | `5` | Mínimo entre dos llamadas. |
| `RASTREO_TTL_MINUTOS` | `60` | Vigencia de un rastreo guardado. |
| `RASTREO_REINTENTO_MINUTOS` | `15` | Espera de una guía que falló sola antes de reintentarla. |
| `RASTREO_PAUSA_LIMITE_MINUTOS` | `15` | Pausa global tras un `429` de DHL. |
| `RASTREO_PAUSA_CREDENCIAL_MINUTOS` | `60` | Pausa global tras un `401`/`403` de DHL. |

`DHL_API_SECRET` no lo usa esta integración (Shipment Tracking – Unified solo pide la key
en `DHL-API-Key`): aunque el entorno lo defina, el código no lo lee.

La key nunca va en el código, en logs ni en la respuesta. Los logs solo registran el
código HTTP y el `correlation-id` de DHL.

## Límites y cuándo se llama a DHL

El plan inicial de DHL da **250 llamadas al día y como máximo una cada 5 segundos**; con
el límite, DHL responde `429`. Por eso:

1. Cada guía guarda su último rastreo (`RastreoGuia`). Solo se vuelve a consultar cuando
   pasó `RASTREO_TTL_MINUTOS` desde la última consulta.
2. Una guía `ENTREGADO` no se vuelve a consultar nunca.
3. **Cada petición llama a DHL a lo más una vez**: la guía vencida más atrasada (primero
   las nunca consultadas). Las demás salen con su último rastreo y `vencido: true`; se
   actualizan en las siguientes consultas.
4. Antes de llamar se aparta la llamada en `CuotaRastreo` (fila por paquetería y día,
   con `select_for_update`): global entre instancias de Vercel. Si ya se llamó hace menos
   de 5 s o se llegó al tope del día, no se llama y la respuesta lo dice en `mensaje`.
   Atómico: la fila se bloquea antes de leer pausa, tope e intervalo y se escribe en la
   misma transacción, así que dos peticiones a la vez no pasan las dos (hay prueba con
   dos hilos).
5. Ni el listado, ni `filtros/`, ni el detalle del despacho llaman a DHL: solo
   `rastreo/`.

### Fallas

- **De una guía** (timeout, conexión, `5xx`, `400`, respuesta inválida): esa guía queda
  en espera `RASTREO_REINTENTO_MINUTOS` (`RastreoGuia.reintentar_desde` y
  `ultimo_error`) y la siguiente petición consulta otra guía pendiente. Su rastreo
  guardado no se toca. Si nunca tuvo datos, queda guardada como `SIN_CONSULTAR`.
- **De todas** (`429`, `401`/`403`): se pausa la paquetería en `CuotaRastreo`
  (`pausado_hasta`, `pausa_motivo`); nadie llama a DHL hasta entonces y ninguna guía
  queda castigada. Así una caída o una key revocada no gastan el tope diario.
- Durante una espera o una pausa la respuesta trae lo guardado con `vencido: true` y el
  motivo en `mensaje`.
- Un `200` cuyo cuerpo no es un objeto con `shipments` en lista es una falla de DHL
  (`RASTREO_API_ERROR`), no una guía no encontrada.

### Timeout y el front

`DHL_TIMEOUT` es de 2 s y es un **tope total** de la llamada, no por fase: si DHL tarda,
la petición corta pronto y regresa lo guardado (regla del repo: ningún endpoint debe
sentirse lento; 2 s ya es el límite). En vivo DHL respondió en ~0.9–1.1 s, así que 2 s
deja margen sin rebasar la regla. El timeout de `requests` aplica por fase (conectar,
cada lectura), así que una respuesta que llega a goteo podía pasar del tope (en vivo
tardó 6.1 s con un tope de 3 s). Por eso
`ClienteDHL` usa `urllib3.Timeout(total=...)` para conectar y esperar los headers, y lee
el cuerpo por partes (`read1`, a lo más un `recv` cada una) con el socket ajustado al
tiempo que queda; al vencer cierra la respuesta y la conexión (sin hilos ni sockets
vivos) y se trata igual que un timeout (`RASTREO_TIMEOUT`: lo guardado o el error, y
espera por guía). Pide `Accept-Encoding: identity` para que cada lectura sea un solo
`recv` sin descompresión de por medio; las respuestas de DHL son de pocos KB.

Lo único fuera del tope es la resolución DNS (`getaddrinfo` no respeta timeouts de
socket); en la práctica está en caché del sistema.

El costo es que una respuesta
lenta pero válida de DHL se pierde y esa guía espera `RASTREO_REINTENTO_MINUTOS`. El
front debe pedir `rastreo/` aparte del detalle del despacho (otra consulta, sin bloquear
la apertura del diálogo), para que una DHL lenta nunca retrase abrir el envío.

## Endpoint

```
GET /api/v1/wms/despachos/{id}/rastreo/
```

Permiso `R-WMS-ENVIO` (superusuario y admin de empresa pasan). Mismo alcance que el
detalle del despacho: otra empresa o sucursal no permitida -> `404`.

Guías que se rastrean: una entrada por guía distinta de `DespachoGuia`, en orden de caja
(la que se repite en varias cajas se consulta y guarda una sola vez y lista sus cajas en
`cajas`), y al final `Despacho.guia`, sin caja, si no es ninguna de las de caja.

### 200

```json
{
  "despacho": 880,
  "paqueteria": "DHL",
  "atribucion": "Delivered by Deutsche Post DHL Group",
  "mensaje": null,
  "guias": [
    {
      "guia": "1234567890",
      "caja": 12,
      "caja_numero": 1,
      "cajas": [{"caja": 12, "caja_numero": 1}, {"caja": 13, "caja_numero": 2}],
      "paqueteria": "DHL",
      "estatus": "EN_TRANSITO",
      "estatus_display": "En tránsito",
      "codigo_paqueteria": "transit",
      "descripcion": "Llegó a la instalación de DHL",
      "ultimo_evento": {
        "fecha": "2026-12-15T10:30:00-06:00",
        "estatus": "EN_TRANSITO",
        "codigo": "transit",
        "descripcion": "Llegó a la instalación de DHL",
        "ubicacion": "GUADALAJARA - MEXICO"
      },
      "eventos": [
        {
          "fecha": "2026-12-15T10:30:00-06:00",
          "estatus": "EN_TRANSITO",
          "codigo": "transit",
          "descripcion": "Llegó a la instalación de DHL",
          "ubicacion": "GUADALAJARA - MEXICO"
        }
      ],
      "consultado_en": "2026-12-16T16:02:11.120000+00:00",
      "vencido": false,
      "mensaje": null
    }
  ]
}
```

- `caja` / `caja_numero`: la primera caja de la guía; `null` cuando es la del despacho.
- `cajas` (agregado en la revisión de EC-1120): todas las cajas que comparten la guía;
  `[]` para la guía del despacho.
- `atribucion`: leyenda que los términos de DHL piden mostrar junto a sus datos.
- `mensaje` (general): por qué algo no se actualizó (intervalo, tope diario, DHL falló
  con rastreo guardado, rastreo no configurado con rastreo guardado, guías pendientes).
- `eventos[].fecha` va tal como la da DHL (ISO 8601; puede venir sin zona: es la hora
  local del evento). `ultimo_evento.fecha` va con zona.
- `ultimo_evento.ubicacion`: la del estatus de DHL; si viene vacía o como código
  (`SGSIN`, `MEX`), la legible del evento más reciente ("Singapore, SG").
- Solo se muestra un envío que de verdad es la guía (ver "Coincidencia de la guía").

### Coincidencia de la guía

DHL busca el número también como id, pieza o referencia de envíos de **otros clientes**
en todo el mundo. En vivo, una guía de Lazzar devolvió 4 envíos de Tailandia, Suecia y
Turquía, y el de Tailandia la traía incluso en `details.pieceIds`; otra guía devolvió un
envío `dgf` de Singapur. Mostrarlos sería enseñar el envío de otro cliente de DHL, así
que la coincidencia es estricta y **siempre exige el país de origen**:

- Cada consulta manda `originCountryCode=DHL_PAIS_ORIGEN` (`MX`). La spec lo describe
  como un dato opcional que "califica" la guía; en vivo DHL devolvió los mismos envíos
  ajenos con o sin él, por eso el filtro de abajo es el que manda.
- Comparando la guía sin espacios y sin distinguir mayúsculas, y el país de
  `origin.address.countryCode` contra `DHL_PAIS_ORIGEN`, un envío se acepta solo si:
  1. su `id` es la guía y el envío es del país, **o no trae país de origen y es de un
     servicio en `SERVICIOS_ID_SIN_ORIGEN`** (hoy solo `express`: DHL Express no manda el
     origen, y así llegan las guías de Lazzar). Cada servicio de DHL numera por separado,
     así que un `id` sin origen de `ecommerce`, `freight`, `dgf`, etc. se rechaza;
  2. la guía está en `details.pieceIds` y el envío es del país;
  3. la guía está en `details.references[].number` y el envío es del país.
- Un `id` exacto de otro país se rechaza. Si `DHL_PAIS_ORIGEN` está vacío, solo se
  acepta el `id` exacto sin país de origen de un servicio de esa lista.
- Con varios aceptados gana el de `id`, luego el de pieza, luego el de referencia.
- Si DHL devuelve envíos pero ninguno se acepta, es lo mismo que un `404`: la guía queda
  `NO_ENCONTRADA`, o conserva su historial con el aviso "DHL ya no devuelve esta guía" si
  ya tenía datos. Nunca se toma el primer envío ni se guarda nada de uno no aceptado.
- `vencido`: `true` si el rastreo guardado ya pasó el TTL o nunca se consultó.
- `mensaje` (por guía): no encontrada, DHL ya no la devuelve, falló la última consulta
  (con la hora de reintento), pendiente de actualizar o historial purgado.

### Errores

Todos con `detail` (lo que muestra el front); los de la paquetería además con
`error`, `message` y `details`, como Facturama.

| Estado | Cuándo | `error` |
|---|---|---|
| 400 | No es paquetería DHL, está cancelado o no tiene guía | (`{"detail": ...}`) |
| 403 / 404 | Sin `R-WMS-ENVIO` / otra empresa o sucursal | |
| 503 | Sin `DHL_API_KEY` y sin rastreo guardado | `RASTREO_NO_CONFIGURADO` |
| 503 | Sin rastreo guardado y no se puede llamar a DHL: respondió `429`, o sigue la pausa por `429`, o faltan segundos del intervalo, o se acabó el tope diario | `RASTREO_LIMITE` |
| 502 | Timeout, conexión, `401/403` de DHL (también mientras dura esa pausa), `5xx` o respuesta inválida, sin rastreo guardado | `RASTREO_TIMEOUT`, `RASTREO_CONEXION`, `RASTREO_CREDENCIAL`, `RASTREO_API_ERROR`, `RASTREO_ERROR` |

Si hay rastreo guardado de alguna guía, esas fallas no son error: responde `200` con lo
guardado, `vencido: true` (o `SIN_CONSULTAR` en las guías sin datos) y el motivo en
`mensaje`. Sin nada guardado, la misma situación responde siempre con el mismo error: la
petición que recibe el `429`/`401` y las siguientes durante la pausa (`CuotaRastreo`
guarda el código en `pausa_codigo`).

Una guía que DHL no conoce (`404` problem+json, o `200` sin `shipments`) es un estado de
esa guía (`NO_ENCONTRADA`), no una falla de la respuesta; se vuelve a consultar al vencer
el TTL. Si la guía ya tenía rastreo, un `404` posterior no lo borra: se conserva estatus,
descripción y eventos, se actualiza `consultado_en` y `mensaje` dice que DHL ya no la
devuelve.

## Estatus

| DHL `statusCode` | `estatus` | `estatus_display` |
|---|---|---|
| `pre-transit` | `PREPARACION` | En preparación |
| `transit` | `EN_TRANSITO` | En tránsito |
| `delivered` | `ENTREGADO` | Entregado |
| `failure` | `INCIDENCIA` | Incidencia |
| `unknown` o cualquier valor nuevo | `DESCONOCIDO` | Sin clasificar |
| (guía no encontrada) | `NO_ENCONTRADA` | No encontrada en la paquetería |
| (sin datos todavía: nunca consultada o solo intentos fallidos) | `SIN_CONSULTAR` | Sin consultar |

DHL avisa que su enum puede crecer: un valor que no conocemos se trata como no definido.
La descripción es `description` de DHL; si no viene, `status` y luego `remark` (en
algunos servicios `status` es un código, por eso va después). No hay diccionario de
traducción: el texto viene en el idioma que DHL tenga disponible. La ubicación es
`addressLocality, countryCode`, sin el código cuando la localidad ya termina en él o en el
nombre del país (`CUAUHTEMOC - DF - MEXICO`, no `..., MX`).

## Términos de DHL

- Los datos de rastreo se borran **30 días después de la entrega**. Al leer, lo vencido
  nunca se muestra (eventos, descripción y ubicación vacíos, sin escribir). Sin
  programador de tareas, solo las peticiones que sí llaman a DHL (a lo más el tope
  diario) purgan en bloque todos los vencidos (un solo `UPDATE` sobre el índice parcial
  `rastreo_guia_por_purgar`; vacía `eventos`, `descripcion` y `ubicacion` y deja el
  estatus); una petición servida de lo guardado no escribe nada.
  `python manage.py purgar_rastreo_paqueteria [--dry-run]` queda para uso manual. La fecha de entrega es la del último estatus o, sin ella, la de la consulta.
- Mostrar `atribucion` ("Delivered by Deutsche Post DHL Group") junto a los datos.

## Otra paquetería

Agregar un cliente que herede `ClienteRastreo` (`base.py`), regrese `ResultadoRastreo`
con los estatus de `RastreoGuia.Estatus` y levante `GuiaNoEncontrada` / `RastreoError`, y
registrarlo en `CLIENTES` (`service.py`). El modelo y el contrato del endpoint no cambian.
