# Archivos del negocio: de hoy a Object Storage

Revisión del código (backend `nucleo-erp` y frontend `lazzar-erp`) de dónde
vive hoy cada archivo y cómo pasarlo al bucket privado `erp-<env>-files`.

## Qué hay hoy

| Dato | Dónde vive | Cómo se guarda la referencia |
|---|---|---|
| **Arte de bordado** (imágenes de cada ubicación) | Servidor de archivos propio detrás de un túnel ngrok. El navegador sube y lista a través de los Route Handlers de Next `/api/embroidery-images` (`src/api/ngrok.api.ts`, token `NGROK_API_TOKEN`). | **URL absoluta** con el host de ngrok (`https://<sub>.ngrok-free.dev/files/Bordados/...`) dentro del JSON `bordado_config.ubicaciones[].imagen` de `CotizacionDetalleTalla` y `PedidoDetalleTalla` (`ventas/models.py`), copiado íntegro a `OrdenBordadoDetalle.bordado_config` (`produccion/models.py`). |
| PDF de la factura del proveedor (EC-397) | En la base: `FacturaProveedor.pdf_adjunto` (`BinaryField`) + `pdf_adjunto_nombre`. | Bytes en la fila. |
| Certificado `.cer` del CSD | `EmpresaSatConfig.archivo_cer` (`FileField`, `upload_to=sat/csd/<empresa>/cer_<archivo>`). No hay `STORAGES`/`MEDIA_ROOT` configurados: usa el disco local, que en Vercel es efímero. | Ruta relativa en la columna. |
| Foto de empleado, contrato, constancia (HR) | No hay subida en el backend. | Texto libre: `foto_url`, `archivo_url`, `constancia_url` (`CharField(255)`). |
| Logo de empresa, avatar | No hay subida en el backend. | `logo_url`, `avatar_url` (`URLField`). |
| PDFs de documentos (OC, pedido, OP, facturas, pólizas…) | **No se guardan**: el navegador los genera con `@react-pdf/renderer` al descargar. Los CFDI oficiales se piden a Facturama a través del backend. | — |

Lo único que de verdad depende de un servidor de archivos hoy es el **arte de
bordado**, y su problema principal es que la URL absoluta del túnel quedó
escrita dentro de JSON en tres tablas: si cambia el host, se rompen todas.

## Destino

- Bucket privado y versionado `erp-<env>-files` (módulo `storage`). Nunca
  público; el navegador recibe **URLs prefirmadas** de vida corta.
- Django es el único que escribe y firma, con `django-storages` sobre la
  **API S3 compatible** de Object Storage. Esa API no acepta instance
  principals: autentica con una *Customer Secret Key* del usuario de servicio
  `svc-erp-<env>-storage`, que solo puede tocar objetos de su bucket.
- En la base se guarda la **llave del objeto** (`empresas/12/bordados/…png`),
  nunca una URL. La URL se calcula al serializar.

### 1. Backend: almacenamiento por defecto

`requirements.txt`: `django-storages[s3]` (trae `boto3`).

```python
# ERP/settings.py
STORAGES = {
    "default": {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "bucket_name": config("OCI_BUCKET"),                  # erp-dev-files
            "endpoint_url": config("OCI_S3_ENDPOINT"),            # salida s3_endpoint_url
            "region_name": config("OCI_REGION"),                  # mx-monterrey-1
            "access_key": config("OCI_S3_ACCESS_KEY"),
            "secret_key": config("OCI_S3_SECRET_KEY"),
            "addressing_style": "path",
            "signature_version": "s3v4",
            "default_acl": None,
            "file_overwrite": False,
            "querystring_auth": True,       # URLs prefirmadas
            "querystring_expire": 3600,     # >= staleTime del front (15 min)
        },
    },
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
```

- `boto3` ≥ 1.36 manda checksums CRC32 por defecto, que los servicios S3
  compatibles no siempre aceptan. Si una subida falla con error de checksum,
  define en el entorno `AWS_REQUEST_CHECKSUM_CALCULATION=when_required` y
  `AWS_RESPONSE_CHECKSUM_VALIDATION=when_required`.
- Firmar una URL es un cálculo local (HMAC): no hace viajes de red, así que
  firmar N imágenes de un listado no agrega latencia (Prioridad 1).
- Con esto `archivo_cer` ya escribe al bucket sin más cambios. Los `.cer`
  subidos en Vercel no sobrevivieron al disco efímero: hay que volver a
  subirlos (o tomarlos de Facturama).
- `STATICFILES_STORAGE` está deprecado desde Django 4.2; al definir
  `STORAGES` se mueve a la llave `staticfiles` como arriba.

### 2. Arte de bordado

1. **Modelo** `ArteBordado` (empresa, llave, nombre original, tipo, tamaño,
   creado_por, fecha) con `get_queryset` por `user.empresa`, como todo dato de
   tenant. La galería se lista de la tabla (una consulta, filtrable), no con
   `LIST` del bucket.
2. **Endpoint** `POST /api/v1/ventas/arte-bordado/` (multipart): valida tipo y
   tamaño (los mismos límites que hoy aplica el Route Handler), guarda en
   `empresas/<empresa_id>/bordados/<uuid>.<ext>` y devuelve
   `{id, llave, url}`. `GET` lista la galería con URLs firmadas.
3. **JSON**: la ubicación guarda `imagen_key`. Los serializers que hoy
   devuelven `imagen` la siguen devolviendo, calculada como URL firmada desde
   `imagen_key`, para que el front no cambie de contrato de golpe.
4. **Migrar lo existente**:
   - Copiar el árbol `Bordados/...` del servidor de archivos al bucket, misma
     ruta relativa bajo `legacy/` (`oci os object bulk-upload` o `rclone`).
   - Migración de datos que recorra `bordado_config` en
     `CotizacionDetalleTalla`, `PedidoDetalleTalla` y `OrdenBordadoDetalle`,
     quite el prefijo `https://<host-ngrok>/files/` y escriba `imagen_key`.
     Idempotente y en lotes; reportar las URLs que no coincidan con el
     prefijo en vez de adivinar.
5. **Frontend**: subir con `v1_api` al endpoint nuevo; borrar
   `src/api/ngrok.api.ts`, `/api/embroidery-images*` y las variables
   `NEXT_PUBLIC_NGROK_BASE_URL` / `NGROK_API_TOKEN`.

**Pendiente de verificar — PDF de cotización:** `QuotePdfDocument` incrusta
`loc.imagen` con `@react-pdf/renderer` en el navegador, que descarga la imagen
con `fetch` y por lo tanto necesita CORS en el origen de la imagen. No
encontré confirmación de que Object Storage permita configurar CORS en un
bucket. Si no lo permite, la salida es servir esa imagen desde el mismo origen
(p. ej. `GET /api/v1/ventas/arte-bordado/<id>/contenido/`, que hace streaming
desde el bucket) solo para el PDF. Probarlo en DEV antes de migrar.

### 3. Lo demás

- `pdf_adjunto` (factura de proveedor) puede quedarse en la base: son pocos
  KB por fila y el listado ya lo excluye con `.defer()`. Moverlo al bucket es
  opcional y sería un `FileField` + migración que suba los bytes.
- `foto_url`, `archivo_url`, `constancia_url`, `logo_url`, `avatar_url`: hoy
  son texto que alguien escribe. Cuando se quiera subir el archivo, mismo
  patrón: `FileField` al storage por defecto y URL firmada al serializar.

## Credenciales

1. `terraform apply` crea el usuario `svc-erp-<env>-storage` (salida
   `storage_service_user_id`), su grupo y la política.
2. Consola → Identidad → Usuarios → ese usuario → *Customer secret keys* →
   *Generate secret key*. La llave secreta se muestra una sola vez.
3. Ponla en el `.env` de la VM (`OCI_S3_ACCESS_KEY` = Access Key,
   `OCI_S3_SECRET_KEY` = secreto) o, mejor, en OCI Vault.

No se genera con Terraform a propósito: quedaría en texto plano en el state.
