<div align="center">
    <p>
        <img src="../assets/facturama_logo.png" width="239">
    </p>
        <h1>Facturama</h1>
        <h3>Genera tus Comprobantes Fiscales de manera rápida y segura con nuestro innovador Software de Facturación .</h3>

  <p>
    <a href="#Productos">Productos</a> ·
    <a href="#Cfdi">CFDI</a> ·
    <a href="#Produccion">Salida a producción</a>
  </p>
</div>


<a id="Productos"></a>
## Productos

__Consultar productos__

```
POST /api/v1/finanzas/facturama/productos
```

<h4>Respuesta (200)</h4> 

```json
[
  {
    "Id": "GtenxmdGJMbQl26GUVmDMQ2",
    "UnitCode": "E48",
    "Unit": "Servicio",
    "IdentificationNumber": "WEB003",
    "Name": "Sitio Web CMS",
    "Description": "Producto de prueba Marca ACME",
    "Price": 999.9999,
    "CodeProdServ": "43232408",
    "ObjetoImp": "02"
  }
]
```

__Consultar por Id__

```
GET /api/v1/finanzas/facturama/productos/{id}
```

<h4>Respuesta (200)</h4>

```json
{
    "Id": "iOWsn89PYb3LzvQEdfnWsA2",
    "UnitCode": "H87",
    "Unit": "PIEZA",
    "IdentificationNumber": "-",
    "Name": "Producto Generico",
    "Description": "Producto General",
    "Category": "GENERAL",
    "Code": "-",
    "Price": 0.0000,
    "CodeProdServ": "01010101",
    "NameCodeProdServ": "",
    "CuentaPredial": "",
    "Taxes": []
}
```

__Nota:__ el id corresponde al valor de facturama, no al del backend (django)

__Crear producto__

```
POST /api/v1/finanzas/facturama/productos/
```

<h4>Body</h4>

```json
{
    "Unit": "",
    "UnitCode": "",
    "IdentificationNumber": "",
    "Name": "",
    "Description": "",
    "Price": 0.0,
    "CodeProdServ": "",
    "ObjetoImp": "",
    "Taxes": [
        {
            "Name": "IVA",
            "Rate": 0.16,
            "IsRetention": false,
            "IsFederalTax": true,
            "IsQuota": false
        }
    ]
}
```

<h4>Respuesta (200)</h4>

```json
{
    "Unit": "Servicio",
    "UnitCode": "E48",
    "IdentificationNumber": "PRUEBA001",
    "Name": "Producto de prueba",
    "Description": "Producto de prueba IVA al 16%",
    "Price": 999.9999,
    "CodeProdServ": "01010101",
    "ObjetoImp": "02",
    "Taxes": [
        {
            "Name": "IVA",
            "Rate": 0.16,
            "IsRetention": false,
            "IsFederalTax": true,
            "IsQuota": false
        }
    ]
}
```

__Actualizar__

```
PUT /api/v1/finanzas/facturama/productos/
```

Envía el objeto completo del producto con los campos modificados. La respuesta sera el mismo objeto con los campos modificados.

__Eliminar un producto__

```
DELETE /api/v1/finanzas/facturama/productos/{id}/
```

Eliminar un producto del catálogo no afecta los CFDIs ya emitidos.

<a id="Cfdi"></a>
## CFDI

__Crear CFDI: retirado__

`POST /api/v1/finanzas/facturama/cfdi/` ya no existe (`405`, Fase 1 CxC 1.6, dic 2026): timbraba un CFDI sin ligarlo a ningún documento del ERP. Se timbra desde el documento:

- Factura: `POST /api/v1/finanzas/facturas/{id}/timbrar/`.
- Nota de crédito: al emitirla (`POST /api/v1/finanzas/notas-credito/`).
- Complemento de pago (REP): `POST /api/v1/finanzas/cobros/{id}/timbrar-rep/`.

Los tres guardan el UUID y el id de Facturama en su documento. Detalle en `DOCS/api/DOCUMENTACION_API.md`, sección «Finanzas - Facturama (CFDI)».

__Listar y consultar CFDIs emitidos__
```
GET /api/v1/finanzas/facturama/cfdi/?rfc=&status=&keyword=&taxEntityName=&folioStart=&folioEnd=&dateStart=&dateEnd=
GET /api/v1/finanzas/facturama/cfdi/{cfdi_id}/
```

Solo CFDIs emitidos (`type=issued`). Desde la Fase 1 CxC (1.6) la lista trae solo los CFDI de facturas, notas de crédito y REP que el usuario ve (empresa y sucursal, como `GET /facturas/`); cada CFDI va tal como lo regresa Facturama (la lista no se pagina). El detalle de un CFDI que no es de un documento visible responde `404`. Los filtros son opcionales y cualquier otro parámetro se ignora.

Acceso: empresa dueña de la cuenta de Facturama + permiso `R-CONTABILIDAD-FACTURACION` (o admin/superusuario). Si no, `403`. Errores de Facturama: su código si es 4xx, `502` si es 5xx o no responde.

__Descargar por formato__
```
GET /api/v1/finanzas/facturama/cfdi/{file_format}/{cfdi_type}/{cfdi_id}/
```

`format` `string` `string`

Formato del archivo a obtener (pdf | xml | html).
​

`format` `string` `string`

Tipo del CFDI: solo `issued`. Otro tipo (`received`, `payroll`…) o un CFDI de un documento que el usuario no ve responde `404` (Fase 1 CxC, 1.6). El acuse de cancelación (`/cfdi/acuse/{formato}/{tipo}/{id}/`) sigue las mismas reglas.
​

`format` `string` `string`

Identificador del CFDI.

__Ejemplos de solicitud:__

```shell
# Descargar PDF
curl --url '{{projectDomain}}/api/v1/finanzas/facturama/cfdi/pdf/issued/jh054AaC04b1wcqSUHYcw2' \
  --header 'Authorization: Basic YOUR_BASE64_CREDENTIALS'

# Descargar XML
curl --url '{{projectDomain}}/api/v1/finanzas/facturama/cfdi/xml/issued/jh054AaC04b1wcqSUHYcw2' \
  --header 'Authorization: Basic YOUR_BASE64_CREDENTIALS'
```

Respuesta: El contenido del archivo en Base64. La respuesta retorna el ‘HTTP Response’ si la petición fue exitosa con un código 200

<h4>Respuesta (200)</h4>

```json
{
    "ContentEncoding": "base64",
    "ContentType": "pdf",
    "ContentLength": 28458,
    "Content": "JVBERi0xLjQKMSAwIG9iago8P....."
}
```


<a id="Produccion"></a>
## Salida a producción

Checklist de la guía oficial de Facturama ([flujo de integración](https://facturama.mx/docs/es/guias/flujo-integracion), leída el 18 dic 2026), con lo que hace o no hace Núcleo en cada punto:

| # | La guía pide | En Núcleo |
| --- | --- | --- |
| 1 | Credenciales de producción y suscripción activa | Variables `FACTURAMA_USERNAME` y `FACTURAMA_PASSWORD` en Vercel (producción). La suscripción y los folios se revisan en la cuenta: Núcleo no los monitorea. |
| 2 | Anualidad de la API pagada | En la cuenta de Facturama. |
| 3 | CSD (.cer y .key) cargado: obligatorio para emitir en producción | En la cuenta de Facturama. Núcleo no avisa cuando el CSD está por vencer. |
| 4 | Cambiar la URL base de `apisandbox.facturama.mx` a `api.facturama.mx` | `FACTURAMA_BASE_URL=https://api.facturama.mx` en Vercel (producción). Si falta, el valor por omisión es el sandbox: desde la Fase 1 CxC (1.5) el servidor de producción **no llama** a Facturama con otro host ni sin credenciales (salvo `FACTURAMA_PERMITIR_SANDBOX=true`, a propósito). |
| 5 | Emitir una factura real de $1.00 y verificar que aparece en el portal del SAT | Manual, después del despliegue. |
| 6 | Reintentos con backoff para errores 5xx | Núcleo no reintenta solo: un timeout o un 5xx deja el documento con `cfdi_pendiente` y se resuelve con `conciliar-cfdi/`, que busca antes de volver a timbrar (Facturama no documenta idempotencia: reintentar a ciegas podría duplicar el CFDI). |

Para revisar la configuración sin ver secretos: `GET /api/v1/finanzas/facturama/estado/` (superusuario o acceso a Facturama). Con todo en orden responde `"ambiente": "produccion"`, `"credenciales": true`, `"listo": true` y `"bloquea": false`; si no, `motivo` dice qué falta.
