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
| `DHL_BASE_URL` | `https://api-eu.dhl.com/track` | Sandbox: `https://api-sandbox.dhl.com/track`. |
| `DHL_TIMEOUT` | `10` | Segundos por llamada. |
| `DHL_IDIOMA` | `es` | Parámetro `language`. DHL lo toma como preferencia; el idioma real llega en `Content-Language` y se guarda en `RastreoGuia.idioma`. |
| `DHL_LIMITE_DIARIO` | `250` | Tope de llamadas por día (UTC). |
| `DHL_INTERVALO_SEGUNDOS` | `5` | Mínimo entre dos llamadas. |
| `RASTREO_TTL_MINUTOS` | `60` | Vigencia de un rastreo guardado. |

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
5. Ni el listado, ni `filtros/`, ni el detalle del despacho llaman a DHL: solo
   `rastreo/`.

## Endpoint

```
GET /api/v1/wms/despachos/{id}/rastreo/
```

Permiso `R-WMS-ENVIO` (superusuario y admin de empresa pasan). Mismo alcance que el
detalle del despacho: otra empresa o sucursal no permitida -> `404`.

Guías que se rastrean: las de `DespachoGuia` (una por caja, por número de caja) o, si el
despacho no tiene guías por caja, `Despacho.guia`.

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

- `caja` / `caja_numero`: `null` cuando la guía es la del despacho (sin guías por caja).
- `atribucion`: leyenda que los términos de DHL piden mostrar junto a sus datos.
- `mensaje` (general): por qué algo no se actualizó (intervalo, tope diario, DHL falló
  con rastreo guardado, rastreo no configurado con rastreo guardado, guías pendientes).
- `eventos[].fecha` va tal como la da DHL (ISO 8601; puede venir sin zona: es la hora
  local del evento). `ultimo_evento.fecha` va con zona.
- `vencido`: `true` si el rastreo guardado ya pasó el TTL o nunca se consultó.
- `mensaje` (por guía): no encontrada, pendiente de actualizar o historial purgado.

### Errores

Todos con `detail` (lo que muestra el front); los de la paquetería además con
`error`, `message` y `details`, como Facturama.

| Estado | Cuándo | `error` |
|---|---|---|
| 400 | No es paquetería DHL, está cancelado o no tiene guía | (`{"detail": ...}`) |
| 403 / 404 | Sin `R-WMS-ENVIO` / otra empresa o sucursal | |
| 503 | Sin `DHL_API_KEY` y sin rastreo guardado | `RASTREO_NO_CONFIGURADO` |
| 503 | DHL respondió `429` y no hay rastreo guardado | `RASTREO_LIMITE` |
| 502 | Timeout, conexión, `401/403` de DHL, `5xx` o respuesta inválida, sin rastreo guardado | `RASTREO_TIMEOUT`, `RASTREO_CONEXION`, `RASTREO_CREDENCIAL`, `RASTREO_API_ERROR`, `RASTREO_ERROR` |

Si hay rastreo guardado de alguna guía, esas fallas no son error: responde `200` con lo
guardado, `vencido: true` y el motivo en `mensaje`.

Una guía que DHL no conoce (`404` problem+json, o `200` sin `shipments`) es un estado de
esa guía (`NO_ENCONTRADA`), no una falla de la respuesta; se vuelve a consultar al vencer
el TTL.

## Estatus

| DHL `statusCode` | `estatus` | `estatus_display` |
|---|---|---|
| `pre-transit` | `PREPARACION` | En preparación |
| `transit` | `EN_TRANSITO` | En tránsito |
| `delivered` | `ENTREGADO` | Entregado |
| `failure` | `INCIDENCIA` | Incidencia |
| `unknown` o cualquier valor nuevo | `DESCONOCIDO` | Sin clasificar |
| (guía no encontrada) | `NO_ENCONTRADA` | No encontrada en la paquetería |
| (nunca consultada, solo en la respuesta) | `SIN_CONSULTAR` | Sin consultar |

DHL avisa que su enum puede crecer: un valor que no conocemos se trata como no definido.
La descripción es `description` de DHL; si no viene, `status` y luego `remark` (en
algunos servicios `status` es un código, por eso va después). No hay diccionario de
traducción: el texto viene en el idioma que DHL tenga disponible.

## Términos de DHL

- Los datos de rastreo se borran **30 días después de la entrega**. El endpoint purga al
  leer (vacía `eventos`, `descripcion` y `ubicacion`; deja el estatus) y
  `python manage.py purgar_rastreo_paqueteria [--dry-run]` purga en bloque los que nadie
  abre. La fecha de entrega es la del último estatus o, sin ella, la de la consulta.
- Mostrar `atribucion` ("Delivered by Deutsche Post DHL Group") junto a los datos.

## Otra paquetería

Agregar un cliente que herede `ClienteRastreo` (`base.py`), regrese `ResultadoRastreo`
con los estatus de `RastreoGuia.Estatus` y levante `GuiaNoEncontrada` / `RastreoError`, y
registrarlo en `CLIENTES` (`service.py`). El modelo y el contrato del endpoint no cambian.
