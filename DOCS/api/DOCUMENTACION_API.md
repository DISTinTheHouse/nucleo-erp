# 📡 Documentación de API para Frontend (Next.js)

## 🌐 Configuración Base

- **Base URL Desarrollo**: `http://localhost:8003` (o tu IP local `192.168.0.X:8003`)
- **Autenticación**: Header `Authorization: Bearer <tu_token>` (Excepto Login)
- **Content-Type**: `application/json` (excepto para subida de archivos)
- **Ids y enteros en el query string (EC-829)**: los parámetros que leen `entero_param`/`id_positivo` (filtros por id de listados y KPIs de compras, ventas, producción, terceros e inventarios; `almacen`/`almacen_id` de los reportes y del auxiliar) aceptan solo dígitos ASCII (`0-9`), hasta 19 y dentro de bigint, con los espacios ASCII de alrededor recortados. Un valor vacío o solo de espacios (también `%C2%A0`) cuenta como ausente. `1_0`, `+5`, `1.0`, dígitos no ASCII (`٣`, `５`) o un número con espacios Unicode (`%C2%A05`) → `400 {"<param>": ["Debe ser un entero válido."]}`; donde el valor debe ser positivo (ids de almacén, ubicación, `limite` del auxiliar), `0` o negativo → `400 {"<param>": ["Debe ser un entero mayor a 0."]}`. Admiten `-` y responden su propia regla de rango: `piezas_min`/`piezas_max` de pedidos, `limite` de `proveedores/kpis/`, `por_columna` del tablero de cotizaciones y `estatus_op` de órdenes de producción. **Siguen laxos, pendientes de otro ticket**: `estatus` (`estatus_param`), `cliente` de cotizaciones (`cliente_param`), los lectores `to_int` de inventarios (`empresa`, `sucursal`, `producto`… en reportes y `existencias/`) y la paginación `limit`/`offset`.
- **Forma del `400` de un parámetro del query string (#1627)**: `{"<param>": ["mensaje"]}`, la clave es el parámetro y el mensaje va en una lista, la misma forma de DRF que un error de campo del cuerpo. La responden todos los filtros de los listados y KPIs: los lectores compartidos (`nucleo.kpis`, `nucleo.listados`, `nucleo.selectores`: ids y enteros, fechas y rangos, booleanos, decimales, `estatus`, `q`, `limit`/`offset` y `{"parametros": [...]}` de los no soportados) y los propios de cada módulo (finanzas, inspecciones de calidad, cotizaciones, pedidos, oportunidades, stock digital, reportes y existencias de inventarios, pickings, surtido, etiquetas RFID, auditoría, catálogo, terceros, producción). Los meses `AAAA-MM` (`mes`, `mes_confirmacion`, `mes_entrega`, `mes_programacion`; pedidos, pedidos programados, existencias por almacén y despachos) también desde #1744: `{"mes": ["Formato AAAA-MM."]}`; antes eran texto. Desde EC-896 y hasta #1627 el mensaje era un texto (`{"<param>": "mensaje"}`). Las validaciones del cuerpo de un `POST`/`PATCH` no cambian: un cliente que lea el primer mensaje debe seguir aceptando texto o lista.
- **Errores de renglón (DRF 3.18, #1589, #1590)**: cuando falla un renglón de una lista (`detalle`, `items`, `lineas`…), el `400` trae solo los renglones con error, por su índice desde 0, y cada mensaje en lista: `{"<campo>": {"1": {"<subcampo>": ["mensaje"]}}}`. Es la forma de DRF y la de las validaciones hechas a mano en `recepciones/onboarding/` (`detalle`, también `ubicacion`/`lote`/`serie` del renglón), `inventarios/operaciones/entrada|salida|ajuste/` (`items`, o `detalle` si se mandó con ese alias), `produccion/pre-ordenes/` (`lineas`, o `tallas`), `produccion/lista-material/` (`materia_prima_detalle`) y `produccion/orden-produccion/` (`orden_produccion_detalle`). `produccion/pre-ordenes/{id}/crear-op/` además agrega `renglones: [{"renglon": 2, "sku": "...", "errores": {...}}]` (renglón de la pre-orden desde 1, con su SKU), solo para los errores por renglón (#1626). Un error de la combinación del renglón va en `non_field_errors`. Los errores del campo completo (lista vacía) son lista de mensajes: `{"detalle": ["..."]}`; en `recepciones/onboarding/` un origen sin nada que recibir va con la llave de su documento, no en `detalle` (#1640). El mensaje de un renglón no repite cuál es (#1628): el índice ya va en la llave, y `recepciones/onboarding/` e `inventarios/operaciones/` dejaron de anteponer «El renglón #N (…)» e «Item #N:» (p. ej. `{"detalle": {"1": {"cantidad_recibida": ["Excede la cantidad pendiente por recibir."]}}}`, `{"items": {"1": {"cantidad": ["Cantidad inválida."]}}}`). Los mensajes sueltos, sin índice en la llave (`{"detalle": ["..."]}`), sí nombran el renglón («El renglón #N …»).

## 🏢 Aislamiento por Empresa (Multi-tenant) — Notas Importantes

La mayoría de endpoints operativos están **acotados por la empresa del usuario** (backend aplica scoping por `empresa` en el servidor).

- **Listados (GET collection)**: si el usuario no tiene `empresa_id` o no hay registros para su empresa, la respuesta esperada es `200 OK` con arreglo vacío `[]`.
- **Detalle (GET /{id}/)**: si el registro no pertenece a la empresa del usuario, el endpoint normalmente responderá `404 Not Found` (no se expone existencia cross-empresa).
- **Superusuario**: puede ver información global según el módulo (sin scoping).
- **Creación/edición**: cuando un recurso requiere `empresa`, usar siempre el `empresa_id` recibido en Login (no inventarlo ni cambiarlo desde el cliente).

---

## 🔐 1. Autenticación y Sesión

### Login

Obtén el token de sesión para el usuario.

- **Endpoint**: `POST /api/v1/login/`
- **Body**:
  ```json
  {
    "email": "admin@empresa.com",
    "password": "password123"
  }
  ```
- **Respuesta (200 OK)**:
  ```json
  {
    "token": "d834958c281321...",
    "user_id": 1,
    "email": "admin@empresa.com",
    "username": "admin",
    "nombre_completo": "Administrador Sistema",
    "es_admin": true,
    "is_superuser": true,
    "is_admin_empresa": true,
    "empresa_id": 1,
    "permisos": ["R-CONF", "E-CONF", "D-CONF", "R-USU", "..."]
  }
  ```
- **Notas importantes para Frontend**:
  - `permisos` es un arreglo de claves de permiso efectivas para el usuario.
  - Incluye automáticamente:
    1. Permisos asignados por Roles.
    2. Overrides de tipo GRANT (UsuarioPermiso).
    3. Excluye Overrides de tipo DENY.
  - Las claves siguen el patrón `X-MODULO`, por ejemplo para el módulo Configuración:
    - `R-CONF` → Lectura
    - `E-CONF` → Edición
    - `D-CONF` → Eliminación
  - Para usuarios `is_superuser=true` o `is_admin_empresa=true`, el backend concede acceso amplio por rol; el frontend puede tratarlos como “tienen todo”, aunque la lista `permisos` pueda estar vacía.

---

## 🔌 1.1 Integración Google (OAuth) — Gmail / Calendar (API)

Esta integración se hace **desde el backend** (para no exponer tokens). El frontend (Next.js) solo inicia el flujo y consume endpoints ya autenticados.

### Google Cloud Console (OAuth Client)

Crear un OAuth Client tipo **Web application** y configurar:

- **Orígenes autorizados de JavaScript**:
  - `https://lazzar-erp.vercel.app` (tu frontend)
  - `https://nucleo-erp.vercel.app` (tu backend)
- **URLs de redireccionamiento autorizadas**:
  - Producción: `https://nucleo-erp.vercel.app/api/v1/ai/google/oauth/callback/`
  - Desarrollo: `http://localhost:8003/api/v1/ai/google/oauth/callback/`

El backend solicita scopes para Drive (lectura), UserInfo (email), Gmail y Calendar.

### Flujo (Next.js)

1. **Iniciar conexión** (obtiene `auth_url`)

- **Endpoint**: `POST /api/v1/ai/google/oauth/connect/`
- **Body**:
  ```json
  {
    "next": "https://lazzar-erp.vercel.app/integraciones/google"
  }
  ```
- **Respuesta (200 OK)**:
  ```json
  {
    "ok": true,
    "provider": "google_drive",
    "auth_url": "https://accounts.google.com/o/oauth2/v2/auth?...",
    "redirect_uri": "https://nucleo-erp.vercel.app/api/v1/ai/google/oauth/callback/",
    "scope": "..."
  }
  ```

Notas:

- En el request de `connect` usar `credentials: "include"` (cookies JWT).
- Luego redirigir el navegador a `auth_url`.

2. **Callback** (lo ejecuta Google)

- **URL**: `GET /api/v1/ai/google/oauth/callback/`
- Google redirige a esta URL con `code` y `state`.
- El backend guarda tokens y finalmente redirige a `next` con query params:
  - `?ok=1&provider=google_drive` si todo salió bien
  - `?ok=0&error=...` si falló

Importante:

- Si el backend responde `invalid_state`, normalmente significa que el flujo **no se inició** con `POST /api/v1/ai/google/oauth/connect/` en el mismo navegador (o faltó `credentials: "include"` en el request).

3. **Consultar estado**

- **Endpoint**: `GET /api/v1/ai/google/oauth/status/`
- Útil para saber si ya está conectado y qué scopes tiene.
- `reconnect_required` (#1796, siempre presente; `false` sin integración): `true` cuando Google rechazó el acceso guardado (un refresh con `invalid_grant`, o un `401`/`403` de Calendar o Gmail). Se queda así hasta que el callback reconecta con éxito o se desconecta la cuenta. `connected` no cambia: solo dice que hay un token guardado. Un `5xx`, `429` o sin red no lo marcan.

### Gmail (API)

Estos endpoints requieren que el usuario ya haya conectado Google con el flujo anterior.

- **Listar mensajes**: `GET /api/v1/ai/google/gmail/messages/?maxResults=20&q=in:inbox`
- **Detalle**: `GET /api/v1/ai/google/gmail/messages/{id}/`
- **Enviar**: `POST /api/v1/ai/google/gmail/send/`
  ```json
  { "to": "cliente@dominio.com", "subject": "Hola", "body": "Mensaje..." }
  ```
  Valida `to`, `body` y `attachments` antes de refrescar el token: una petición inválida responde su `400` sin llamar a Google.
  - **Documento del ERP (#1901)**: `documento_tipo` (`factura`, `cotizacion` u `orden_compra`) y `documento_id`, opcionales: los dos o ninguno (`null` cuenta como ausente). Sin ellos es la redacción libre de siempre, sin códigos. Con ellos se valida antes que todo lo demás (también antes de pedir la cuenta de Google) y sin llamar a Google:
    - `400` en el campo que falta: ``{"documento_id": ["Requerido cuando se envía `documento_tipo`."]}`` (o `documento_tipo`, con el mensaje al revés). Tipo desconocido: `{"documento_tipo": ["Tipo de documento inválido: \"pedido\". Valores permitidos: factura, cotizacion, orden_compra."]}`. Un `documento_id` que no es entero, menor a 1 o fuera de bigint: `400 {"documento_id": [...]}`.
    - `403 {"detail": "No tienes permiso para esta acción (CÓDIGOS)."}` sin los códigos con que el front ofrece «Enviar correo»: `factura`, leer Facturación (`R-CONTABILIDAD-FACTURACION` o `R-CONTABILIDAD`) **y** `E-FIN-FACTURAS`; `cotizacion`, `R-CRM`, `R-CRM-COTIZACIONES`, `R-MESACONTROL` o `R-MESACONTROL-COTI` (la lectura de cotizaciones); `orden_compra`, `R-COMPRAS-OC`. Superusuario y admin de empresa pasan.
    - `404 {"detail": "Factura no encontrada."}` (`Cotización no encontrada.`, `Orden de compra no encontrada.`), igual para uno inexistente, si está fuera del alcance de su detalle: otra empresa (superusuario incluido), una sucursal que no tiene (facturas) u otro vendedor (cotizaciones), salvo superusuario y admin de empresa; una OC eliminada tampoco. El permiso va antes: sin el código, `403` aunque el documento no exista.
- **Errores de Google (#1790)**: los tres endpoints siguen la regla de `calendar/events` (#1717).
  - Un `400` de Gmail responde `400 {"ok": false, "error": ...}`: Gmail rechazó la petición (p. ej. un `pageToken` o un `id` que no acepta, o un destinatario inválido).
  - Un `401`/`403` de Gmail, o un refresh token que Google ya no acepta (`invalid_grant`), responde `400` con `"reconnect_required": true`, igual que sin cuenta conectada o sin el permiso de Gmail.
  - Un `5xx` o `429`, sin red o sin respuesta a tiempo (también al refrescar el token) responde `502` sin `reconnect_required`.
  - Antes, todo error de Gmail era un `502` y un refresh fallido, un `500`.

### Calendar (API)

- **Listar eventos**: `GET /api/v1/ai/google/calendar/events/?timeMin=&timeMax=&maxResults=&pageToken=`
  - `timeMin` / `timeMax` (#1718): fecha y hora ISO 8601 **con zona**, como las pide Google: `2026-12-08T10:00:00-06:00` o `2026-12-08T16:00:00.000Z` (lo que da `toISOString()`). Sin `timeMin`, desde ahora. `timeMax` es exclusivo y debe ser posterior a `timeMin`. Un valor inválido, sin zona o un rango vacío o al revés → `400 {"timeMin": ["..."]}` (o `{"timeMax": [...]}` si falta `timeMin` y `timeMax` ya pasó), sin llamar a Google.
  - `maxResults`: 1–250, 50 por omisión. `pageToken`: el `nextPageToken` de la página anterior.
  - Errores de Google (#1717): su `400` → `400 {"ok": false, "error": ...}` (parámetros de la consulta, p. ej. un `pageToken` que no acepta); `401`/`403`, o un refresh token que Google ya no acepta (`invalid_grant`) → `400` con `"reconnect_required": true`, igual que sin cuenta conectada; `5xx`, `429` o sin red → `502`. Antes todo error de Google era un `502` que pedía reconectar.
- **Crear evento**: `POST /api/v1/ai/google/calendar/events/`

---

## 🏢 2. Contexto de Usuario (Empresas y Sucursales)

### Mis Empresas (Listado Simple)

Lista las empresas a las que el usuario tiene acceso explícito. Usar para el **Selector de Empresa**.

Solo empresas **activas**, con el mismo criterio que acepta `cambiar-empresa` (EC-843): al superusuario todas las activas; a los demás, las activas de su M2M `empresas`. Su empresa activa sale siempre, aunque esté inactiva, para mostrar dónde está. Orden: `razon_social` y luego `id`.

- **Endpoint**: `GET /api/v1/nucleo/mis-empresas/`
- **Respuesta**:
  ```json
  [
    {
      "id": 1,
      "codigo": "EMP001",
      "razon_social": "Mi Empresa S.A. de C.V.",
      "rfc": "XAXX010101000",
      "logo": "http://..."
    }
  ]
  ```

### Cambiar Empresa Activa (EC-843)

Todo el ERP lee y escribe solo en la empresa activa (`user.empresa`). **Solo el superusuario** la cambia, y solo la suya, a cualquier empresa activa. El M2M `empresas` no da acceso a este endpoint.

- **Endpoint**: `POST /api/v1/nucleo/cambiar-empresa/`
- **Body**: `{ "empresa": 55 }`
- **Respuesta `200`**: el mismo payload que `GET /api/auth/user/` (con `empresa` y `empresa_id` ya actualizados). No hace falta volver a iniciar sesión: el JWT solo lleva el id del usuario y la siguiente petición ya opera en la empresa nueva.
- **Efectos**: `sucursal_default` pasa a la primera sucursal activa de la empresa nueva por `codigo` (`null` si no tiene); `sucursales` y `departamentos` quedan vacíos (el superusuario no se acota por sucursal). Queda un `AuditoriaEvento` (`modulo="usuarios"`, `accion="CAMBIAR_EMPRESA"`) en la empresa nueva con el alcance anterior. No cambia el M2M `empresas`, roles, overrides ni `is_admin_empresa`.
- **Misma empresa**: `200` con la misma respuesta, sin cambios, aunque esté inactiva. Se compara con la empresa guardada en la BD al momento del cambio (fila bloqueada), no con la que tenía la sesión al autenticar.
- **Errores**: `403` si no es superusuario; `400 {"empresa": ["Empresa no válida."]}` en cualquier otro caso: no existe, está inactiva, el id no es válido, viene `null` o falta `empresa` (mismo cuerpo en todos).
- **Único camino**: ni `/api/auth/user/`, ni `/api/v1/usuarios/`, ni el Web Core (`/core/usuarios/<id>/editar/`), ni el admin de Django dejan cambiar la empresa propia.

### Bandera `es_mesa_control` (EC-944)

`GET /api/auth/user/`, el objeto `user` de la respuesta de login (`POST /api/auth/login/`, también tras el segundo paso de MFA) y la respuesta de `cambiar-empresa` traen `es_mesa_control: bool`, de solo lectura. Es la misma decisión que aplican las acciones de Mesa de Control (`seguridad.role_identity.es_mesa_control`), así que el frontend debe mostrar esos controles solo cuando vale `true`:

- **Acciones que la usan**: cotizaciones `autorizar`, `rechazar`, `aceptar-cambios`, `rechazar-cambios`; pedidos `cancelar`, `retener`, `liberar`, `editar-mesa-control` y `editar-mesa-control-contexto`, `programar`, `vincular-sku-muestra`, y `clasificacion`/`fecha_confirmacion` en el alta o el `PATCH`. Sin ella responden `400 {"permiso": "Acción disponible solo para mesa de control."}`. La cancelación de documentos WMS acepta además el permiso `WMS-CANCELAR`.
- **Vale `true`** para el superusuario y el admin de empresa, y para un usuario activo con un rol activo de su empresa activa cuyo departamento sea Mesa de Control (`clave_departamento` `MESACONTROL`, o inferido del código/nombre del rol).
- **No cuentan** los códigos `R-MESACONTROL*` en `permisos` (por rol u override): dan lectura de pantallas, no las acciones.
- Un `PATCH /api/auth/user/` que la mande responde `400` y no cambia nada.

### Mis Sucursales

Lista las sucursales permitidas para el usuario dentro de una empresa específica.

- **Endpoint**: `GET /api/v1/nucleo/mis-sucursales/?empresa_id=1`
- **Respuesta**:
  ```json
  [
    {
      "id": 5,
      "codigo": "SUC-MTY",
      "nombre": "Sucursal Monterrey"
    }
  ]
  ```

### Sucursales (Gestión Completa)

Permite ver detalles y editar sucursales.

**Permisos**:

- **Superusuario**: Acceso total.
- **Admin Empresa**: Puede ver, crear, editar (`PUT`/`PATCH`) y desactivar (`DELETE`) las sucursales de su propia empresa.
- **Usuario Normal**: Solo lectura. Escribir responde `403 {"detail": "Solo un administrador de la empresa puede hacer este cambio."}` (#1946; antes se podía).
- **Listar**: `GET /api/v1/nucleo/sucursales/`
- **Detalle**: `GET /api/v1/nucleo/sucursales/{codigo}/`
- **Editar**: `PATCH /api/v1/nucleo/sucursales/{codigo}/` (Requiere `is_admin_empresa=True`)

---

## 🔢 3. Series y Folios

Configuración de series y folios consecutivos para documentos (Facturas, Pedidos, etc.) por sucursal.

**Permisos de escritura (#1946), también en `/api/v1/nucleo/monedas/`:** `POST` exige `C-CONFIGURACION`, `PUT`/`PATCH` `E-CONFIGURACION` y `DELETE` `D-CONFIGURACION`; sin el código, `403 {"detail": "No tienes permiso para esta acción (E-CONFIGURACION)."}`. Superusuario y administrador de empresa pasan siempre. Las lecturas no cambian. Una moneda **global** (`empresa: null`) es de todas las empresas: solo el superusuario la edita o la da de baja; los demás, administrador incluido, reciben `403` (#1959).

### Listar Series

Obtiene las series configuradas para la empresa del usuario.

- **Endpoint**: `GET /api/v1/nucleo/series-folios/`
- **Respuesta**:
  ```json
  [
    {
      "id_serie_folio": 1,
      "sucursal": 5,
      "tipo_documento": "FACTURA",
      "serie": "F",
      "folio_actual": 105,
      "relleno_ceros": 6,
      "separador": "-",
      "incluir_anio": true
    }
  ]
  ```

### Crear Serie

- **Endpoint**: `POST /api/v1/nucleo/series-folios/`
- **Body**:
  ```json
  {
    "sucursal": 5,
    "tipo_documento": "FACTURA",
    "serie": "F",
    "relleno_ceros": 6,
    "separador": "-",
    "incluir_anio": true
  }
  ```

### Dos sucursales con la misma serie (#1957)

- **Configurar**: el alta y la edición responden `400 {"serie": ["La sucursal Matriz ya usa esta serie para PEDIDO y las dos generarían los mismos folios. Usa otra serie o un prefijo distinto."]}` si otra serie activa de otra sucursal de la empresa produce los mismos folios para el mismo `tipo_documento` (sin distinguir mayúsculas). No choca si cambia la serie, el prefijo, el sufijo, los ceros o el año, ni si los rangos `folio_inicial`–`folio_final` no se enciman. Una serie que ya chocaba se puede seguir editando.
- **Generar**: pedido, packing, OC, recepción, devolución a proveedor, OP, OB, OR, OCM, salida a maquila y cobro saltan el folio que ya tiene otro documento del mismo tipo, como ya hacían facturas (#1904), pólizas (#1573), notas de crédito, picking y transferencias (#1245). La serie avanza hasta el folio libre, así que puede dejar huecos. Antes, según el documento, se repetía el folio o cada intento respondía 400, 409 o 500.
- El folio de pedido y el de packing son únicos por empresa (`uq_pedido_empresa_folio`, que no aplica a los pedidos sin folio, y `uq_packing_empresa_folio`). Los de compras y producción son únicos en todo el sistema: también se salta el que tenga otra empresa.

---

## 🛡️ 4. Roles y Permisos

### Gestión de Roles

Permite a un Admin de Empresa o Superusuario gestionar los roles y sus permisos asociados.

- **Base URL**: `/api/v1/seguridad/roles/`

### Catálogo de Permisos (para Matrix)

Endpoint para listar el catálogo global de permisos. Este endpoint se usa para pintar la tabla/matriz de permisos en frontend.

- **Endpoint**: `GET /api/v1/seguridad/permisos/`
- **Permisos**: Usuario autenticado (cualquier rol).
- **Query Params (opcionales)**:
  - `q`: búsqueda por `clave`, `nombre` o `descripcion`
  - `modulo`: filtra por módulo (ej. `ventas`, `clientes`)
- **Ejemplo**: `GET /api/v1/seguridad/permisos/?modulo=clientes&q=read`
- **Respuesta (200 OK)**:
  ```json
  [
    {
      "id": 10,
      "clave": "R-CLIE",
      "nombre": "read",
      "descripcion": "Permite ver clientes",
      "modulo": "clientes"
    }
  ]
  ```

### Asignar Permisos a un Rol

Endpoint específico para actualizar masivamente los permisos de un rol (Matrix de Permisos).

- **Endpoint**: `GET /api/v1/seguridad/roles/{id}/permisos/`
- **Descripción**: Obtiene la lista de IDs de permisos actualmente asignados al rol.
- **Respuesta (200 OK)**:
  ```json
  {
    "permisos": [1, 5, 8, 12]
  }
  ```
- **Endpoint**: `PUT /api/v1/seguridad/roles/{id}/permisos/`
- **Descripción**: Reemplaza completamente los permisos del rol con la nueva lista de IDs proporcionada.
- **Body**:
  ```json
  {
    "permisos": [1, 5, 8, 12, 15]
  }
  ```
- **Respuesta (200 OK)**:
  ```json
  {
    "status": "Permisos actualizados correctamente",
    "permisos": [1, 5, 8, 12, 15]
  }
  ```

---

## 🔎 4.1 Buscador Global

- **Endpoint**: `GET /api/v1/search/?q=texto&limit=5` (`IsAuthenticated`). Código: `nucleo/api/search.py`.
- Busca en varias entidades a la vez y devuelve los resultados **agrupados por tipo**, en el orden de la tabla de abajo:

```text
{
  "q": "texto", "limit": 5, "longitud_minima": 2, "longitud_minima_nombre": 3,
  "grupos": [{"tipo": "pedido", "etiqueta": "Pedidos", "hay_mas": false,
              "resultados": [{"tipo", "id", "codigo", "titulo", "subtitulo", "estatus"}]}]
}
```

- `limit`: resultados por grupo; por defecto 5, tope 25. `hay_mas` indica que el grupo se recortó.
- **Umbrales de `q`**:
  - menos de 2 caracteres: no se consulta nada; los grupos visibles llegan vacíos (200, no error);
  - 2 caracteres: sólo se consultan los campos de CÓDIGO (prefijo) y el id de las cotizaciones. Un grupo sin ninguno de los dos llega vacío;
  - 3 o más: además se consultan los campos de NOMBRE (subcadena).
- **Coincidencia**: CÓDIGO = prefijo sin distinguir mayúsculas (`istartswith`); NOMBRE = subcadena sin distinguir mayúsculas (`icontains`); ID (sólo `cotizacion`, #1863) = el `id` exacto cuando `q` son dígitos ASCII, con o sin `#` delante y con o sin ceros a la izquierda (`1850`, `#1850`, `# 1850`, `#01850`; `²`, `12a` o miles de dígitos no son id). Los resultados no se rankean: cada grupo sale en el orden natural de su entidad, salvo la cotización encontrada por id, que va primero y cuenta para `limit` y `hay_mas` (no se repite si también coincide por nombre).
- **Visibilidad**: cada entidad declara sus claves de permiso; basta tener UNA. La entidad sin permiso **se omite** de `grupos` (no llega vacía). Superusuario e `is_admin_empresa` ven todas. El alcance de filas (empresa, sucursal, vendedor, soft delete) es el mismo que el del ViewSet de cada entidad.

| `tipo` | Etiqueta | CÓDIGO (prefijo, 2+) | NOMBRE (subcadena, 3+) | Permisos (basta uno) | Orden |
|---|---|---|---|---|---|
| `pedido` | Pedidos | `folio` | `cliente_nombre`, `cliente_razon_social` | `R-CRM-PEDIDOS`, `R-WMS-PEDIDOS`, `R-COMPRAS-PEDIDOS`, `R-MESACONTROL-PEDIDOS`, `R-PRODUCCION-OB`, `R-PRODUCCION-OR`, `R-PRODUCCION-CM`, `R-COMPRAS-OC`, `R-WMS-PICKING` | más reciente primero |
| `orden_bordado` | Órdenes de bordado | — | `folio_bordado` | `R-PRODUCCION-OB` | más reciente primero (`fecha_inicio`) |
| `orden_reflejante` | Órdenes de reflejante | — | `folio_reflejante` | `R-PRODUCCION-OR` | más reciente primero (`fecha_inicio`) |
| `orden_corte_manga` | Órdenes de corte de manga | — | `folio_ocm` | `R-PRODUCCION-CM` | más reciente primero (`fecha_inicio`) |
| `cliente` | Clientes | — | `nombre`, `razon_social`, `correo` | `R-CRM-CLIENTES`, `R-MESACONTROL-CLIENTES`, `R-CONTABILIDAD-CLIENTES`, `R-CONTABILIDAD` | alfabético |
| `cotizacion` | Cotizaciones | — (sí el `id` exacto, 2+, ver *Coincidencia*) | nombre y razón social del cliente | `R-CRM-COTIZACIONES`, `R-CRM`, `R-MESACONTROL-COTI`, `R-MESACONTROL` | más reciente primero |
| `producto` | Productos | `sku` | nombre de la variante, nombre del producto | `R-CATALOGO-PRODUCTOS` ⚠️ | nombre del producto, sku |
| `factura` | Facturas | `folio` | nombre y razón social del cliente | `R-CONTABILIDAD-FACTURACION`, `R-CONTABILIDAD` | `fecha_emision` desc |
| `oportunidad` | Oportunidades | — | `titulo`, `nombre_contacto`, `cliente.nombre` (si lo ve) | `R-CRM-OPORTUNIDADES`, `R-CRM` | más reciente primero |

**Regla de los permisos de visibilidad**: las claves de una entidad son las que le permiten al usuario *abrir* esa entidad en algún lugar del frontend.
- `orden_bordado` / `orden_reflejante` / `orden_corte_manga`: sólo la clave de sección (`R-PRODUCCION-OB` / `R-PRODUCCION-OR` / `R-PRODUCCION-CM`); el código de módulo `R-PRODUCCION` no abre esas rutas.
- `factura` / `cliente`: en Contabilidad la lectura es jerárquica (EC-746, ver *Permisos de finanzas*): el código de módulo `R-CONTABILIDAD` abre todas las secciones y cada clave de sección (`R-CONTABILIDAD-FACTURACION`, `R-CONTABILIDAD-CLIENTES`) sólo la suya, así que ambas cuentan.
- `cotizacion`: `R-CRM` / `R-MESACONTROL` sí cuentan, porque los dashboards de esos módulos (`/sales`, `/operations`) abren cotizaciones.
- `pedido`: incluye claves de otras secciones (OB/OR/CM, OC, picking) porque esas vistas enlazan al pedido y la ruta `/orders/[id]` las acepta.

- **`oportunidad`**: se busca por **subcadena** en el título, en el nombre del contacto y en el nombre del cliente, este último solo si el usuario puede ver a ese cliente (mínimo **3 caracteres**). El vendedor ve las suyas y el admin de empresa las de su empresa; las dadas de baja no salen. La fila trae `titulo`, `subtitulo` y `estatus` con el estado calculado (`Nueva`, `Contactada`, `Cotizada`, `Ganada`, `Perdida`). Va al final de `grupos`, así que no cambia el orden de los demás. `titulo` es el nombre de la oportunidad con la misma regla que el resto de la app: el título; si no hay, el nombre del cliente (solo si el usuario puede ver a ese cliente: el superusuario y el admin de empresa siempre, aunque esté dado de baja; el resto, con la regla de `/terceros/clientes/`); si no, el contacto; y si no, `Oportunidad #<id>`. `subtitulo` es lo siguiente de esa cadena que no repita el título: con título propio, el cliente (si lo ve) o el contacto; con el cliente como título, el contacto; con el contacto o el respaldo como título, `null` (igual que en los demás grupos cuando no hay subtítulo). Se usa el `nombre` del cliente, no la razón social.
- **`orden_bordado`**: el folio real tiene el año delante (`2026-OB-00017`), por eso se busca por **subcadena** y no por prefijo: `OB-00017`, `00017` y `2026-OB` la encuentran, pero hace falta un mínimo de **3 caracteres** (con 2 el grupo llega vacío). No se busca por folio del pedido ni por cliente; esos datos sólo aparecen en `subtitulo` (`"<folio pedido> · <cliente>"`).
- **`orden_reflejante`**: misma plantilla que `orden_bordado`. Folio `2026-OR-00006` por **subcadena** (`OR-00006`, `00006`, `2026-OR`), mínimo **3 caracteres**; folio del pedido y cliente sólo en `subtitulo`.
- **`orden_corte_manga`**: misma plantilla. Folio `2026-CM-00005` (serie `CM`, no `OCM`) por **subcadena** (`CM-00005`, `00005`, `2026-CM`), mínimo **3 caracteres**. Excepción: la generación automática desactivada en `ventas` tiene un respaldo que crea folios `OCM-<folio pedido>`; si existieran, esas órdenes sí aparecerían al buscar el folio del pedido (hoy no hay ninguna).
- **`cotizacion`**: no tiene folio; `codigo` es `null` y la identidad es `id` (el front la pinta `#01850`). Se busca por nombre y razón social del cliente (3+) y por id (2+, #1863). `titulo` es la razón social del cliente, su nombre o `Sin cliente` (una cotización sin cliente sólo se encuentra por id); `subtitulo`, la OC.
- **`factura`**: folio `FAC-<n>` por prefijo (`00024` sólo no la encuentra). Excluye facturas con soft delete.
- **`producto`**: ⚠️ la clave `R-CATALOGO-PRODUCTOS` **no existe todavía en el catálogo de permisos** (BD) y está pendiente de decisión; mientras tanto sólo superusuario e `is_admin_empresa` ven este grupo. Busca sobre variantes (`ProductoVariante`) activas; `estatus` es siempre `null`.

---

## 👥 5. Gestión de Usuarios

API completa para gestionar el personal de la empresa (cajeros, vendedores, gerentes).

**Permisos**:

- **Superusuario**: lista, ve, edita y elimina solo usuarios de **su empresa activa** (EC-843; otra empresa → `404`, sin empresa → lista vacía). Puede mover a uno de esos usuarios a otra empresa **activa** (a una inactiva → `400 {"empresa": "Empresa no válida."}`; reenviar la empresa que ya tiene el usuario vale aunque esté inactiva), pero no cambiar su propia `empresa` aquí (`403`): eso se hace con `POST /api/v1/nucleo/cambiar-empresa/`.
- **Admin Empresa**: Puede crear, editar y eliminar usuarios que pertenezcan a **su misma empresa**. No puede conceder `is_superuser`, `is_admin_empresa` ni `is_staff`, ni al crear ni al editar → `403`. Reenviar el valor que el usuario ya tiene sí se permite.

### Endpoints

- **Listar**: `GET /api/v1/usuarios/`
- **Crear**: `POST /api/v1/usuarios/`
- **Detalle**: `GET /api/v1/usuarios/{id}/`
- **Editar**: `PATCH /api/v1/usuarios/{id}/`
- **Eliminar**: `DELETE /api/v1/usuarios/{id}/`. Si el usuario registró documentos operativos (OC, recepciones, movimientos, ajustes o reservas de inventario, OP y órdenes de bordado, reflejante o corte de manga con sus avances, picking, packing, transferencias, etiquetas RFID, pólizas, despachos…) → `409 {"detail": "No se puede eliminar porque tiene registros ligados: …"}` y no se borra nada (#1711; antes el borrado se llevaba esos documentos en cascada). Para darlo de baja, bloquéalo (`PATCH {"estatus": "bloqueado"}`, que apaga `is_active`). Sin historial se borra con `204`.
- **Selector (EC-1141)**: `GET /api/v1/usuarios/selector/`, para los selectores de vendedor con búsqueda en servidor. Contrato de los `selector/`: `q` (cada una de sus primeras 10 palabras, el resto se ignora, en `first_name` o `last_name`, sin distinguir mayúsculas; no busca en el correo), `limit` (50 por omisión, máx. 500), `offset` e `ids`, siempre `{count, next, previous, results}`. Fila: `{id, nombre_completo, activo}` (`nombre_completo` como en `catalogo/`: sin nombre, el correo; `activo` es `is_active`; sin `email`, porque lo lee cualquier autenticado). Usuarios de la empresa activa (`empresa_ids_lectura`, superusuario incluido; sin empresa, vacío), en orden de `nombre_completo` (un usuario sin nombre, por su correo) e `id`. `?activo=`: sin él, `true` o `1`, sólo activos; `false`/`0`, sólo inactivos; `todos`, ambos; otro valor → `400 {"activo": ["Debe ser true, false o todos."]}` (los mismos valores que los selectores de RH). `?es_vendedor=true`: sólo quien es `vendedor` de alguna cotización o está asignado a algún cliente (`Cliente.vendedores`) **de la empresa activa**, los dos pasos de la regla del vendedor de una factura (`finanzas/services/factura_vendedor.py`); sin él o `false` no filtra; otro valor → `400`. `ids=1,2` resuelve lo ya elegido sin `q`, `activo` ni `es_vendedor`, también inactivos, pero sólo de la empresa activa. Mismo acceso que `catalogo/` (cualquier autenticado). `catalogo/` no cambia.

### Ejemplo: Crear Usuario (Cajero)

El backend asigna automáticamente la empresa del administrador que crea el usuario.

- **Endpoint**: `POST /api/v1/usuarios/`
- **Body**:
  ```json
  {
    "username": "cajero_sucursal1",
    "email": "cajero@miempresa.com",
    "password": "Password123!",
    "first_name": "Juan",
    "last_name": "Perez",
    "sucursal_default": 5,
    "sucursales": [5],
    "roles": [3],
    "estatus": "activo"
  }
  ```

### Roles (asignación por API)

- **Listar roles disponibles (para selector)**: `GET /api/v1/seguridad/roles/`
  - Devuelve roles filtrados automáticamente por la empresa del usuario (si no es superusuario).
- **Asignar roles al crear/editar usuario**:
  - Enviar `roles` como lista de IDs (reemplaza la asignación actual).
  - Ejemplo: `PATCH /api/v1/usuarios/{id}/` con body `{ "roles": [3, 5] }`
  - La respuesta incluye `roles_ids` con los IDs asignados.

---

## 🏭 6. Gestión de Empresas (CRUD Completo)

Endpoint principal para administración de empresas.

**Permisos**:

- **Superusuario**: Acceso total (Crear, Leer Todas, Actualizar, Eliminar).
- **Usuario Normal**: Solo lectura (Lista filtrada a sus empresas asignadas). No puede crear ni editar.
- **Listar**: `GET /api/v1/nucleo/empresas/`
- **Crear**: `POST /api/v1/nucleo/empresas/` (Solo Superusuario)
- **Detalle**: `GET /api/v1/nucleo/empresas/{id_o_codigo}/` (Acepta ID numérico o Código)
- **Actualizar**: `PUT/PATCH /api/v1/nucleo/empresas/{id_o_codigo}/` (Solo Superusuario)

### Crear Empresa (Ejemplo - Solo Superusuario)

Al crear una empresa, el superusuario se asigna automáticamente a ella.

- **Endpoint**: `POST /api/v1/nucleo/empresas/`
- **Body**:
  ```json
  {
    "codigo": "EMP-NUEVA",
    "nombre_fiscal": "Nueva Empresa S.A.",
    "nombre_comercial": "Mi Nueva Empresa",
    "rfc": "XAXX010101000",
    "regimen_fiscal": "601",
    "codigo_postal": "64000",
    "pais": "MEX",
    "moneda": "MXN"
  }
  ```
- **Respuesta (201 Created)**: Objeto de la empresa creada.

---

## 📜 7. Catálogos del SAT (Facturación)

Recupera todos los catálogos fiscales necesarios para llenar formularios de facturación o configuración de empresa.

- **Endpoint**: `GET /api/v1/nucleo/sat/catalogos/`
- **Respuesta**:
  ```json
  {
    "regimenes_fiscales": [
      { "id_sat_regimen_fiscal": 1, "codigo": "601", "descripcion": "General de Ley Personas Morales", ... }
    ],
    "usos_cfdi": [...],
    "metodos_pago": [...],
    "formas_pago": [...]
  }
  ```
- **Regímenes (#1895, #1897):** el catálogo trae los 19 regímenes de CFDI 4.0 del SAT (601, 603, 605-608, 610-612, 614-616, 620-626) con `aplica_fisica`/`aplica_moral` del SAT. La migración `nucleo.0019_regimenes_fiscales_sat` agrega 616, 620, 621, 622, 623 y 624 y corrige las banderas de 606 (física), 610 y 626 (física y moral), 609 (moral) y 613 (física); no borra ni cambia descripciones. `populate_sat_catalogs` siembra lo mismo.

### Claves de Producto/Servicio SAT

Catálogo extenso (52,513 registros, ~5.7 MB completo) para clasificar productos.
**Nota**: Soporta búsqueda por código o descripción (contiene, sin distinguir mayúsculas ni acentos: á, é, í, ó, ú, ü y ñ cuentan como su letra sin acento, así que `camion` encuentra «Camión» y `nino` encuentra «Niño», #1833; índices GIN trigram). Otros signos (à, ç, ö…) sí se distinguen.

- **Endpoint**: `GET /api/v1/nucleo/sat/prod-serv/?q={busqueda}&limit={n}&offset={m}`
- **Ejemplo**: `/api/v1/nucleo/sat/prod-serv/?q=computadora&limit=20`
- **Paginación opcional (#1661)**: sin `limit`, el arreglo completo como siempre (evítalo: son 52 mil filas). Con `limit` (máximo 500) responde `{count, next, previous, results}`. Va en orden de código. `?ordering=` (campos de la respuesta; uno inválido se ignora) desempata por código en la dirección del primer campo (#1834): `descripcion` ordena como `descripcion,codigo` y `-descripcion` como `-descripcion,-codigo`, así que las páginas no repiten ni pierden filas. Un `limit` que no es entero positivo, o un `offset` negativo o no entero, responde `400 {"limit"|"offset": [...]}`.
- **Respuesta** (con `limit`):
  ```json
  {
    "count": 1,
    "next": null,
    "previous": null,
    "results": [
      {
        "id_sat_prodserv": 105,
        "codigo": "43211507",
        "descripcion": "Computadores de escritorio",
        "activo": true
      }
    ]
  }
  ```

### Claves de Unidad SAT

Catálogo de unidades de medida (H87, KGM, etc.; 2,418 registros).
**Nota**: Soporta búsqueda por código o descripción (sin distinguir mayúsculas ni acentos, #1833), y la misma paginación opcional (`limit`/`offset`, #1661) y el mismo `?ordering=` con desempate por código (#1834) que prod-serv.

- **Endpoint**: `GET /api/v1/nucleo/sat/unidades/?q={busqueda}&limit={n}`
- **Ejemplo**: `/api/v1/nucleo/sat/unidades/?q=pieza`
- **Respuesta** (sin `limit`):
  ```json
  [
    {
      "id_sat_unidad": 5,
      "codigo": "H87",
      "descripcion": "Pieza",
      "activo": true
    }
  ]
  ```

### Unidades de Medida (CORE)

Unidades de medida internas del sistema (PZA, KG, MTR), utilizadas en los productos.
Generalmente se mapean a una clave SAT, pero este catálogo es el que se usa en la definición del producto.

- **Listar**: `GET /api/v1/nucleo/unidades-medida/`
- **Respuesta**:
  ```json
  [
    {
      "id": 1,
      "clave": "PZA",
      "nombre": "Pieza",
      "estatus": true
    }
  ]
  ```

### Impuestos

Catálogo de impuestos configurados en el sistema (IVA 16%, ISR, etc.).

- **Listar**: `GET /api/v1/nucleo/impuestos/`
- **Respuesta**:
  ```json
  [
    {
      "id": 1,
      "codigo": "IVA16",
      "nombre": "IVA 16%",
      "tasa": "0.160000",
      "tipo": "trasladado",
      "estatus": true
    }
  ]
  ```

---

## 📦 8. Inventarios (Almacenes y Ubicaciones)

Gestión de almacenes y ubicaciones para operaciones de inventario.

**Permisos**:

- **Lectura**: cualquier usuario autenticado, datos filtrados por empresa y sucursales permitidas.
- **Crear/Editar**: requiere `is_admin_empresa=true` o superusuario.
- **Eliminar**: requiere `is_admin_empresa=true` o superusuario.

**Alcance y reglas**:

- Los listados se filtran por empresa activa y sucursales permitidas del usuario.
- **Almacén**: fuerza consistencia `empresa = sucursal.empresa`.
- **Ubicación**: fuerza consistencia, empresa/sucursal se derivan del almacén.

### Almacenes

- **Listar**: `GET /api/v1/inventarios/almacenes/`
- **Respuesta**:
  ```json
  [
    {
      "id_almacen": 1,
      "empresa": 1,
      "sucursal": 5,
      "codigo": "ALM-MTY-01",
      "nombre": "Almacén Principal Monterrey",
      "estatus": "ACTIVO",
      "tipo_almacen": "PT",
      "permite_entrada": true,
      "permite_salida": true,
      "permite_transferencia": true,
      "requiere_ubicacion": false,
      "created_at": "2024-01-15T10:00:00Z",
      "updated_at": "2024-01-15T10:00:00Z"
    }
  ]
  ```
- **Tipo y flags (#1859)**: `tipo_almacen` (`MP` por omisión, `PT`, `PROCESO`, `CUARENTENA`, `DEVOLUCION`, `TRANSITO`) y los booleanos `permite_entrada`, `permite_salida`, `permite_transferencia` y `requiere_ubicacion` (`false` por omisión) se capturan en el alta y la edición y viajan en la respuesta; antes se descartaban sin error. Un valor inválido es `400` con el error de DRF y no guarda nada: `{"tipo_almacen": ["\"EMBARQUE\" no es una elección válida."]}`, `{"permite_salida": ["Debe ser un booleano válido."]}`. Con JSON, un `PUT` o `PATCH` que no los manda los deja como estaban (en multipart o form, un `PUT` sin los booleanos los guarda en `false`).
  - Qué controlan: `permite_entrada`, el destino del picking y del traslado (WMS); `permite_salida`, el origen del picking y de lo que se vende; `requiere_ubicacion`, la recepción a ese almacén exige `ubicacion` por renglón; `tipo_almacen`, la categoría en reportes y stock (`PT`, `PROCESO`, `TRANSITO`).
  - **Almacén de embarque (#1842)**: el WMS lo identifica por `nombre` `EMBARQUE` (sin distinguir mayúsculas); para sugerirlo y aceptarlo como destino del picking y del traslado debe estar `ACTIVO` y con `permite_entrada: true`. `EMBARQUE` no es un `tipo_almacen`. Déjenlo (igual que `APARTADOS`) con `permite_salida: false`: ventas toma existencias de todo almacén `ACTIVO` con ese flag y ahí está lo ya surtido.
- **Alcance**: la sucursal debe ser de la empresa activa del usuario, superusuario incluido; si no, `400` `{"empresa": ["No tiene acceso a esta empresa"]}` sin guardar nada (antes el superusuario recibía `403` pero el almacén quedaba creado en la otra empresa).
- **Detalle**: `GET /api/v1/inventarios/almacenes/{id_almacen}/`
- **Crear**: `POST /api/v1/inventarios/almacenes/`
- **Editar**: `PATCH /api/v1/inventarios/almacenes/{id_almacen}/`
- **Eliminar**: `DELETE /api/v1/inventarios/almacenes/{id_almacen}/`

### Ubicaciones

- **Permiso (EC-1038)**: las lecturas piden `R-CONFIGURACION` (superusuario y admin de empresa pasan siempre); las escrituras siguen para admin de empresa o superusuario.
- **Listar**: `GET /api/v1/inventarios/ubicaciones/`
  - Sin `limit`: arreglo plano (los formularios de alta de movimiento y traspaso lo piden con `?almacen=<id>&estatus=ACTIVO`). Con `limit` (máx. 500) y `offset`: `{count, next, previous, results}`.
  - `vista=lista`: alias de la misma fila. Otro valor → `400`.
  - Filtros (inválidos → `400`): `almacen`, `estatus` y `tipo_ubicacion` (varios separados por coma), `sucursal` (la del almacén).
  - `search`: contiene en `pasillo`, `rack`, `nivel`, `posicion` o el nombre del almacén.
  - `ordering`: `almacen_nombre`, `pasillo`, `rack`, `nivel`, `posicion`, `estatus`, `tipo_ubicacion`, `created_at`, `id` (= `id_ubicacion`). Nulos al final, desempate por `id_ubicacion`; por defecto el más reciente primero. Otro campo → `400`.
  - **Listado estricto (#1708)**: un parámetro que no admite → `400 {"parametros": ["Parámetros no soportados: page. Soportados: almacen, estatus, limit, offset, ordering, search, sucursal, tipo_ubicacion, vista."]}`; antes se ignoraba con `200` y la respuesta parecía filtrada. `filtros/` admite y valida el mismo conjunto. `format` siempre pasa; va después del `403` y antes de validar los valores. El detalle y las escrituras no cambian.
- **Respuesta**:
  ```json
  [
    {
      "id_ubicacion": 2,
      "empresa": 1,
      "sucursal": 1,
      "almacen": 1,
      "tipo_ubicacion": "RESERVA",
      "estatus": "ACTIVO",
      "pasillo": "BB",
      "rack": "02",
      "nivel": "",
      "posicion": "",
      "orden_recorrido": 0,
      "bloqueada_entrada": false,
      "bloqueada_salida": false,
      "permite_mezcla_productos": false,
      "permite_mezcla_lotes": false,
      "almacen_nombre": "PRODUCTO TERMINADO",
      "nombre_completo": "PRODUCTO TERMINADO - BB-02--",
      "created_at": "2026-06-10T07:04:28-06:00",
      "updated_at": "2026-06-10T07:04:28-06:00"
    }
  ]
  ```
- **Catálogos**: `GET /api/v1/inventarios/ubicaciones/filtros/` con los mismos filtros, sin `search`: `{almacenes: [{id, nombre}], sucursales: [{id, nombre}], estatus: [...], tipos_ubicacion: [...]}` presentes.
- **Detalle**: `GET /api/v1/inventarios/ubicaciones/{id_ubicacion}/`
- **Crear**: `POST /api/v1/inventarios/ubicaciones/`
- **Editar**: `PATCH /api/v1/inventarios/ubicaciones/{id_ubicacion}/`
- **Eliminar**: `DELETE /api/v1/inventarios/ubicaciones/{id_ubicacion}/`

### Existencias (Stock)

Permite consultar el inventario actual.
**Nota de Seguridad**: Los resultados se filtran automáticamente según las sucursales y empresas permitidas para el usuario.

- **Listar**: `GET /api/v1/inventarios/existencias/`
- **Respuesta**:
  ```json
  [
    {
      "id": 105,
      "producto": {
        "id": 1,
        "nombre": "Camiseta Básica",
        "sku": "CAM-BAS-NEG-M",
        "tipo": "PT",
        "tipo_id": 2
      },
      "producto_variante": {
        "id": 15,
        "sku": "CAM-BAS-NEG-M"
      },
      "almacen": {
        "id": 1,
        "nombre": "Almacén Principal Monterrey"
      },
      "ubicacion": {
        "id": 10,
        "nombre": "Pasillo 1, Rack 3, Nivel 2"
      },
      "stock": 50,
      "cantidad": "50.0000",
      "fecha_actualizacion": "2026-06-27T09:00:00Z"
    }
  ]
  ```
- **Notas**:
  - `Existencia` soporta `producto` de forma directa.
  - `producto_variante` queda como opcional para escenarios donde sí aplique.
  - Las existencias se afectan por operaciones o recepciones, no por crear una orden de compra.
  - **`stock` (#1820)**: en el listado, el detalle (`GET existencias/{id}/`) y las respuestas del alta y la edición, `stock` = `max(int(cantidad), 0)` (piezas enteras de `cantidad`, nunca negativas), la misma regla de `por-almacen/`. Ya no se lee la columna espejo `Existencia.stock`, desfasada en filas que movieron TR, despachos o sus reintegros. `ordering=stock` / `-stock` ordena por ese mismo valor; los demás campos de `ordering`, igual que antes. Llaves y tipos no cambian, y el `stock` que mande un alta o una edición se sigue guardando en la columna.

- **Existencias de un almacén, paginadas (pantalla de stock, EC-774)**: `GET /api/v1/inventarios/existencias/por-almacen/`
  - Solo lectura. Reemplaza `existencias/?almacen_id=X&limit=all` en la pantalla de stock (WMS, Compras y Producción); el listado de arriba no cambia.
  - `almacen_id`: **obligatorio**, entero positivo (si falta o es inválido → `400`). Un almacén fuera del alcance del usuario (o inexistente) da resultado vacío, no `403`. Superusuario: cualquier almacén.
  - Paginación `limit`/`offset` (`PaginacionOpcionalLimitOffset`): sin `limit` regresa la lista completa (arreglo); con `limit` regresa `{count, next, previous, results}`. `limit` máximo 500. `limit` que no es entero positivo u `offset` negativo o no entero → `400` (#950).
  - `search`: contiene, sin distinguir mayúsculas, sobre el **nombre** y el **SKU** de la fila (producto, variante o SKU de muestra).
  - Filtros (un parámetro cada uno; las opciones salen de `por-almacen/resumen/`):
    - `nombre`, `tipo`, `color`: igualdad **exacta** sobre el valor mostrado (`producto_info.nombre`/`tipo`/`color`).
    - `ubicacion`: `id_ubicacion` (entero positivo, si no `400`).
    - `existencias`: rango de `stock`: `cero` (< 1), `1-10`, `11-100`, `mas-100` (≥ 101). Otro valor → `400`.
    - `mes`: `AAAA-MM` de `fecha_actualizacion` en hora de México. Otro formato → `400`. Las filas sin fecha no entran en ningún mes.
    - `estado`: `full` | `ok` | `low` | `critical` (ver abajo). Otro valor → `400`.
  - `ordering`: separado por comas, `-` = descendente, sobre `sku`, `nombre`, `tipo`, `color`, `stock`, `fecha_actualizacion`, `ubicacion_nombre`, `id`. Los NULL van siempre al final y se agrega `id` como desempate. Campos fuera de la lista se ignoran. Por defecto: `-fecha_actualizacion,-id`.
  - `estado` = `stock / max_stock` del almacén completo (sin filtros): > 80 % `full` (Óptimo), > 40 % `ok` (Normal), > 15 % `low` (Bajo), el resto `critical` (Crítico). `max_stock` = mayor `stock` del almacén, nunca menor a 0; con 0 todo es `critical`.
  - **Respuesta** (con `limit=1`):
    ```json
    {
      "count": 3127,
      "next": "https://.../existencias/por-almacen/?almacen_id=1&limit=1&offset=1",
      "previous": null,
      "results": [
        {
          "id": 8441,
          "producto_info": {"nombre": "PRUEBA EC-671 REVIEW B (CLAUDE)", "sku": "MP774-703-G", "tipo": null, "color": "MARINO"},
          "ubicacion_info": {"id_ubicacion": 63, "nombre_completo": "PRODUCTO TERMINADO - AB-09-02-07"},
          "stock": 9,
          "cantidad": "9.0000",
          "fecha_actualizacion": "2026-11-03T14:01:41.393887-06:00",
          "estado": "critical"
        }
      ]
    }
    ```
  - `producto_info` se resuelve igual que en el listado: el `producto` de la fila o el de su variante; sin ninguno, el SKU de muestra (`tipo: null`). Sin variante, `sku` y `color` son `null`. `producto_info` es `null` solo si la fila no tiene producto, variante ni muestra. `ubicacion_info` es `null` sin ubicación; `nombre_completo` lleva el almacén **de la ubicación**.

- **Resumen de un almacén (KPIs y opciones de filtros)**: `GET /api/v1/inventarios/existencias/por-almacen/resumen/?almacen_id=X`
  - Mismo `almacen_id` obligatorio y mismo alcance. Siempre es del **almacén completo**: ignora `search` y los filtros.
  - **Respuesta**:
    ```json
    {
      "almacen_id": 1,
      "max_stock": 2300,
      "kpis": {"total_registros": 3127, "skus_en_existencia": 3125, "requiere_stock": 20, "total_stock": 6207178},
      "opciones": {
        "nombre": [{"value": "330 ANTI-CUT LENARD BLANCO", "label": "330 ANTI-CUT LENARD BLANCO"}],
        "tipo": [{"value": "MP", "label": "MP"}, {"value": "PT", "label": "PT"}],
        "color": [{"value": "AMARILLO", "label": "AMARILLO"}],
        "ubicacion": [{"value": 1, "label": "PRODUCTO TERMINADO - AA-01-01-01"}],
        "mes": [{"value": "2026-11", "label": "Noviembre 2026"}]
      }
    }
    ```
  - `kpis`: `total_registros` = filas; `skus_en_existencia` = filas con `stock > 0`; `requiere_stock` = filas en estado `low` o `critical`; `total_stock` = suma de `stock`. Cuentan filas, no SKUs distintos (igual que la pantalla).
  - `opciones`: valores distintos del almacén, sin vacíos, en orden alfabético (`mes`: el más reciente primero). `value` es lo que se manda en el filtro del mismo nombre.

- **Reporte de cierre por periodo**: `GET /api/v1/inventarios/existencias/reporte-existencias-periodo/`
- **Uso esperado en frontend**:
  - Seleccionar `fecha_inicio`
  - Seleccionar `fecha_final`
  - Seleccionar `almacen_id`
  - Clic en generar reporte
- **Permiso (EC-822)**: `R-CORE-REPORTES`, también en `exportar/` (superusuario y admin de empresa pasan; `R-CORE` solo no basta). Sin él → `403`, en JSON aunque se pida el archivo.
- **Query params mínimos**:
  - `fecha_inicio`: requerido, formato `YYYY-MM-DD`; una fecha inexistente (`2026-02-30`) también es `400`, con el mensaje "no es una fecha válida: ese día no existe."
  - `fecha_final`: requerido, formato `YYYY-MM-DD`
  - `almacen_id` (alias `almacen`): opcional si el usuario quiere un almacén específico; si se omite, regresa todos los almacenes visibles para el usuario. Se toma el primer alias no vacío; no numérico, `0` o negativo → `400 {"almacen": ...}` (EC-822). Un almacén válido pero fuera del alcance o inexistente da `200` vacío.
  - `filtros` siempre es `{"almacen_id": <el pedido o null>}`, haya o no resultados.
- **Paginación**: aplica únicamente sobre `results` (el detalle por almacén/producto/variante). `fecha_inicio`, `fecha_final`, `filtros`, `resumen` y `resumen_por_almacen` son agregados de todo el periodo/consulta, no solo de la página actual.
  - `page`: opcional, número de página (default `1`)
  - `page_size`: opcional, tamaño de página (default `200`, sin máximo). El reporte se calcula completo en cada página; para descargarlo entero usar `exportar/` (abajo).
- **Fórmula de cierre**:
  - `existencia_final = existencia_inicial + entradas - salidas`
  - `costo_total_existencia_final = sum(existencia_final * costo_unitario_final)`
  - En la respuesta, `salidas` se entrega como valor positivo para facilitar la lectura del reporte.
- **Origen de los movimientos**: la bitácora de existencias (`AuditoriaEvento`) y, para lo que ella no registra, el ledger (`MovimientoInventarioDetalle`, #1019): las **transferencias** (salida del almacén de origen y entrada al de destino; el almacén de cada lado es el de su ubicación o el de la TR) y las **salidas por despacho**. Así cuentan en el periodo y, después del corte, en la existencia final; también las TR anteriores a que la TR escribiera evento. Los eventos `TRANSFERENCIA` de la bitácora se ignoran para no contarlas dos veces. Una consulta más, constante.
- **Ejemplo**:
  - `GET /api/v1/inventarios/existencias/reporte-existencias-periodo/?fecha_inicio=2026-07-01&fecha_final=2026-07-31&almacen_id=1&page=1&page_size=200`
- **Respuesta**:

  ```json
  {
    "count": 450,
    "next": "https://.../reporte-existencias-periodo/?almacen_id=1&fecha_final=2026-07-31&fecha_inicio=2026-07-01&page=2",
    "previous": null,
    "results": [
      {
        "almacen_id": 1,
        "almacen_codigo": "PT-MTY",
        "almacen_nombre": "Almacén PT Monterrey",
        "producto_id": 8275,
        "producto_variante_id": 2284,
        "producto_nombre": "GORRA CAZADOR",
        "sku": "GOR-CAZ-NEG-UNI",
        "color": "NEGRO",
        "talla": "UNITALLA",
        "existencia_inicial": "10.0000",
        "entradas": "5.0000",
        "salidas": "2.0000",
        "existencia_final": "13.0000",
        "costo_unitario_final": "140.00",
        "costo_existencia_final": "1820.00"
      }
    ],
    "fecha_inicio": "2026-07-01",
    "fecha_final": "2026-07-31",
    "filtros": {
      "almacen_id": 1
    },
    "resumen": {
      "existencia_inicial": "120.0000",
      "entradas": "35.0000",
      "salidas": "20.0000",
      "existencia_final": "135.0000",
      "costo_total_existencia_final": "18900.00"
    },
    "resumen_por_almacen": [
      {
        "almacen_id": 1,
        "almacen_codigo": "PT-MTY",
        "almacen_nombre": "Almacén PT Monterrey",
        "existencia_inicial": "120.0000",
        "entradas": "35.0000",
        "salidas": "20.0000",
        "existencia_final": "135.0000",
        "costo_total_existencia_final": "18900.00"
      }
    ]
  }
  ```

  - `count`/`next`/`previous`/`results` son la paginación estándar de DRF sobre el arreglo de detalle (antes expuesto como `detalle`).
  - `fecha_inicio`, `fecha_final`, `filtros`, `resumen` y `resumen_por_almacen` se mantienen igual que antes de paginar: reflejan todo el resultado filtrado, no cambian entre páginas.
  - `filtros.almacen_id`: el almacén pedido, `null` sin filtro de almacén (antes del EC-814 traía el almacén de la última fila).

- **Exportar a PDF o XLSX (EC-814)**: `GET /api/v1/inventarios/existencias/reporte-existencias-periodo/exportar/?formato=pdf|xlsx`
  - Mismos query params, alcance (empresa + sucursales del usuario) y 400 que el JSON (`fecha_inicio`/`fecha_final` requeridos; `empresa`, `sucursal`, `producto`, `producto_variante` y sus alias `*_id`), con el reporte completo (sin `page`/`page_size`). A diferencia del JSON, `almacen`/`almacen_id` es **obligatorio**: sin él → `400 {"almacen": ...}` (todos los almacenes juntos tardan cerca de 3 s). Las fechas se validan antes que el almacén. `formato`: `pdf` (default) o `xlsx`; otro valor → `400 {"formato": ...}`.
  - Mismo contenido que el PDF que armaba el front: A4 horizontal; encabezado con almacén, filtros aplicados, periodo, registros y fecha de generación (hora de México); resumen del periodo; columnas SKU, Producto, Color, Talla, Almacén, Exist. Inicial, Entradas, Salidas, Exist. Final, Costo Unitario, Costo Total. Importes sin símbolo de moneda. En XLSX las cantidades e importes son números.
  - Archivo: `reporte-existencias-{código de almacén|todos}-{fecha_inicio}-a-{fecha_final}.{pdf|xlsx}` en `Content-Disposition: attachment`. Para leer el nombre desde el navegador, CORS tendría que exponer `Content-Disposition` (hoy no lo expone); el front puede seguir armando el suyo.

- **Reporte de existencias + producción + compras (mesa de control)**: `GET /api/v1/inventarios/existencias/reporte-existencias-produccion-compras/`
- **Para qué sirve**: reemplaza el Excel manual que mesa de control usaba para dar seguimiento a cuándo van a llegar las órdenes de producción y las compras pendientes de un SKU. Por producto muestra, con desglose por talla, lo disponible en almacenes de Producto Terminado y lo que ya está en producción; y lo que viene pendiente de compra (total y, en renglones por SKU, por talla) — cada uno con su folio, fecha de entrega estimada y comentarios, para saber cuándo llega sin cruzar pantallas de producción y compras.
- **No confundir con `reporte-existencias-periodo`** (arriba): ese es el cierre contable entradas/salidas de un rango de fechas; este es una foto del momento (disponible + lo que viene en camino), pensado para decidir resurtido.
- **Query params** (todos opcionales):
  - `producto` / `producto_id`: filtra a un producto específico.
  - `sku` / `q`: coincidencia parcial contra `sku` de la variante, o `nombre`/`codigo` del producto.
  - `empresa`/`empresa_id`, `sucursal`/`sucursal_id`, `almacen`/`almacen_id`: mismo alcance de almacenes que `reporte-existencias-periodo` (`_build_report_almacenes_queryset`); no abren el scope del usuario, solo lo acotan dentro de lo ya visible. `almacen` usa el mismo lector estricto que los reportes por periodo (EC-822): primer alias no vacío; no numérico, `0` o negativo → `400 {"almacen": ...}`. `empresa`/`sucursal` inválidos siguen ignorándose.
- **Alcance**: solo considera almacenes con `tipo_almacen = PRODUCTO_TERMINADO` dentro del alcance del usuario (empresas + sucursales). Si el usuario no tiene ningún almacén PT visible, responde `{"resultados": []}`.
- **Sin paginar**: `resultados` es la lista completa (agrupada por producto, no por variante), ordenada por `codigo`.
- **Qué cuenta como "en producción"**: detalle de `OrdenProduccion` con `activo=True` y `estatus_op` distinto de `COMPLETADO`/`CANCELADO`. Una OP completada o cancelada no debe seguir "reservando" resurtido, así que se excluye aunque siga activa en el sistema.
- **Qué cuenta como "pendiente de compra"**: detalle de `OrdenCompra` con `activo=True` y `estatus` distinto de `RECIBIDA`/`CANCELADA`/`BORRADOR`, y solo la parte aún no recibida (`cantidad - Σ RecepcionDetalle.cantidad_recibida`); si ya no queda pendiente, la línea no aparece aunque la OC siga "abierta".
- **Compras por talla**: `compras_pendiente_cantidad` es el total del producto. `compras_por_talla` desglosa solo los renglones de OC con `producto_variante` (O de PT); los de MP o legados sin variante quedan solo en el total. `producto` y `sku` también buscan por la variante del renglón de OC.
- **`fecha_entrega_estimada` en `OrdenProduccion`**: campo nuevo (antes no existía), mismo criterio que `OrdenCompra.fecha_entrega_estimada` — capturado por producción, nullable.
- **`comentarios`**: en `ordenes_produccion` es `OrdenProduccion.observaciones`; en `ordenes_compra` es `OrdenCompra.observaciones`.
- **Ejemplo**: `GET /api/v1/inventarios/existencias/reporte-existencias-produccion-compras/?sku=2125CIE`
- **Respuesta**:

  ```json
  {
    "resultados": [
      {
        "producto_id": 145,
        "codigo": "2125CIE",
        "descripcion": "Camisa Oxford Cielo",
        "disponible_por_talla": { "CH": "487.0000", "M": "761.0000" },
        "produccion_por_talla": { "CH": "175.0000", "M": "300.0000" },
        "total_por_talla": { "CH": "662.0000", "M": "1061.0000" },
        "disponible_total": "1248.0000",
        "produccion_total": "475.0000",
        "compras_pendiente_cantidad": "70.0000",
        "compras_por_talla": { "CH": "40.0000" },
        "ordenes_produccion": [
          {
            "folio": "OP-000123",
            "estatus_display": "Pendiente",
            "fecha_entrega_estimada": "2026-10-02",
            "comentarios": "Resurtido urgente"
          }
        ],
        "ordenes_compra": [
          {
            "folio": "OC-2026-0088",
            "estatus_display": "Parcialmente recibida",
            "fecha_entrega_estimada": "2026-10-10",
            "comentarios": "Insumo tela oxford"
          }
        ]
      }
    ]
  }
  ```

### Movimientos de Inventario

Movimientos del ledger (`MovimientoInventario`, EC-1038): una fila por movimiento (encabezado). Antes el listado servía la bitácora (`AuditoriaEvento`) con un tope silencioso de 200; el ledger tiene todo lo de la bitácora más lo que ella no registra (despachos de WMS, parte de las recepciones y los movimientos anteriores a ella).

- **Alcance**: empresa activa (sin ella, `[]`); superusuario y admin de empresa ven todas sus sucursales y el resto `sucursales_permitidas()`, la misma regla que Traspasos. Aplica al listado, `resumen/`, `filtros/` y los tres detalles; el reporte por periodo y `auxiliar/` conservan la suya. `empresa_id`/`empresa` ya no son parámetros.
- **Permiso**: `R-CONFIGURACION` para el listado, `resumen/` y `filtros/`; el detalle acepta además los códigos de `/orders` (`CODIGOS_PEDIDO_NEUTRO`, incluye `R-COMPRAS-OC` y `R-WMS-PICKING`), `R-CORE` y `R-CORE-REPORTES`. Superusuario y admin de empresa pasan siempre; sin el código → `403`. `auxiliar/` sigue sin código y los reportes con `R-CORE-REPORTES`.
- **Listar**: `GET /api/v1/inventarios/movimientos/`
  - Sin `limit`: arreglo plano con **todos** los movimientos visibles (sin tope). Con `limit` (máx. 500) y `offset`: `{count, next, previous, results}`. `limit` u `offset` inválidos → `400` (también `offset` sin `limit`, que si es válido se ignora). En `resumen/` y `filtros/` de movimientos, traspasos y ubicaciones, `ordering`, `vista`, `limit` y `offset` válidos se ignoran e inválidos → `400`.
  - `vista=lista`: fila ligera. Otro valor → `400`.
  - Filtros (inválidos → `400`): `tipo` (`ENTRADA`, `SALIDA`, `AJUSTE`, `TRANSFERENCIA`; varios separados por coma), `usuario`, `almacen` (algún renglón sale de él o entra a él, con la precedencia del reporte por periodo: ubicación → almacén del renglón → documento), `sucursal`, `fecha_desde`/`fecha_hasta` (`AAAA-MM-DD`, días de México, inclusivos).
  - `search`: contiene, sin distinguir mayúsculas, en el folio del documento de origen (también `AJ-<id>`, `DEV-<id>`, `MOV-<id>`), el nombre del usuario, las observaciones o el SKU (catálogo o producción) / nombre del producto de algún renglón. Varias palabras: cada una debe coincidir.
  - `ordering`: `fecha` (= `fecha_movimiento`), `tipo_movimiento`, `usuario_nombre`, `sucursal_nombre`, `almacen_nombre` (el de origen o, sin él, el de destino), `renglones`, `id`; `-` descendente, varios por coma. Nulos al final, desempate por `id`. Por defecto `-fecha`. Otro campo → `400`.
  - **Listado estricto (#1708)**: un parámetro que no admite → `400 {"parametros": ["Parámetros no soportados: tipos. Soportados: almacen, fecha_desde, fecha_hasta, limit, offset, ordering, search, sucursal, tipo, usuario, vista."]}`, también en `resumen/` y `filtros/`, que admiten el mismo conjunto. Antes se ignoraba con `200` y la respuesta parecía filtrada (`?tipos=` por `tipo`, `?page=` por `offset`). `format` siempre pasa; va después del `403` y antes de validar los valores. El detalle, `auxiliar/` y los reportes no cambian.
- **Fila ligera** (`vista=lista`):
  ```json
  {
    "id": 891,
    "tipo_movimiento": "SALIDA",
    "fecha_movimiento": "2026-12-04T15:44:28-06:00",
    "usuario": 4,
    "usuario_nombre": "Usuario Demo",
    "sucursal": 1,
    "sucursal_nombre": "Toneles",
    "almacen_origen": 6,
    "almacen_origen_nombre": "GERALDINO",
    "almacen_destino": null,
    "almacen_destino_nombre": null,
    "origen_tipo": "PEDIDO",
    "origen_folio": "PED-0001",
    "renglones": 1
  }
  ```
  `almacen_*` es el del primer renglón que lo tenga (`null` del lado que el tipo no usa: la ENTRADA sólo tiene destino; la SALIDA y el AJUSTE, origen). `origen_tipo`/`origen_folio` siguen la regla del reporte por periodo (sin documento: `AJUSTE` / `MOV-<id>`).
- **Fila completa** (sin `vista`): la ligera más `empresa`, `observaciones`, `origen_id` y los ids de cada documento (`pedido`, `entrega`, `devolucion`, `ajuste_inventario`, `recepcion`, `transferencia`, `op`, `despacho`, `factura`). Ninguna fila trae `antes_json`, `despues_json`, `ip` ni `user_agent`.
- **Tarjetas**: `GET /api/v1/inventarios/movimientos/resumen/` con los mismos filtros y `search`, sobre todo el conjunto:
  ```json
  {
    "generado_en": "2026-12-07T13:22:58Z",
    "total": 387,
    "hoy": 0,
    "ajustes": 1,
    "precision": "99.74",
    "volumen": [
      {"unidad": "cm", "cantidad": "2718.0000"},
      {"unidad": "m", "cantidad": "2962.9040"},
      {"unidad": "pz", "cantidad": "69547.5000"},
      {"unidad": null, "cantidad": "16426.0000"}
    ]
  }
  ```
  `hoy`: movimientos del día de México. `ajustes`: tipo `AJUSTE`. `precision`: `(1 − ajustes/total) × 100` con 2 decimales, `"100.00"` sin movimientos. `volumen`: Σ|cantidad| de los renglones por la clave de `unidad_medida` del producto (renglón sin producto o producto sin unidad → `null`, al final); en un AJUSTE cuenta `|cantidad_despues − cantidad_antes|` (su `cantidad` es la final) o, sin esos campos, el delta de la bitácora; sin ninguno, el renglón no suma. Las unidades se mezclan en el catálogo (#1703): no sumar entre unidades.
- **Catálogos**: `GET /api/v1/inventarios/movimientos/filtros/` con los mismos filtros, sin `search`: `{tipos: [...], usuarios: [{id, nombre}], almacenes: [{id, nombre}]}` presentes.
- **Detalle**: `GET /api/v1/inventarios/movimientos/{id}/`, `{id}/detalles/` y `formal/{id}/detalles/` devuelven lo mismo: encabezado y renglones del movimiento del ledger (`id` del listado o `movimiento_inventario_id` del reporte por periodo). Si no lo encuentra (id inexistente o no numérico, de otra empresa o sucursal, o usuario sin empresa): `404 {"movimiento": "Movimiento no encontrado."}`. Los filtros, `search` y `ordering` no afectan el detalle.

- **Auxiliar de movimientos (kardex de un SKU)**: `GET /api/v1/inventarios/movimientos/auxiliar/`
  - **Una sola llamada.** El front manda lo que escribe el usuario en `q`:
    - si hay **una** coincidencia (o un SKU exacto, de catálogo o de producción `MP...`) → regresa `variante` + el kardex;
    - si hay **varias** → `variante: null` y `opciones` (máx. 20) para elegir una; `hay_mas: true` si hay más de 20 (pedir que afine la búsqueda); al elegir, se vuelve a llamar con `producto_variante=<id>`;
    - si no hay ninguna → `variante: null`, `opciones: []`.
  - **Alcance**: el de los reportes hermanos: empresa + sucursales permitidas del usuario (por almacén). Movimientos, existencias y almacenes de otras sucursales no salen; un `almacen` fuera de alcance regresa el kardex vacío.
  - **Query params**:
    - `q`: SKU, SKU de producción o descripción (busca por palabras, acepta texto incompleto).
    - `producto_variante`: id de la variante (salta la búsqueda). Se manda `q` o `producto_variante`. No numérico o `<= 0` → 400 (también `almacen`).
    - `limite`: opcional, máximo de renglones en `results` (default 500, máx. 5000). Llegan los más recientes del rango y `results_truncado: true` si hubo más; el saldo y el resumen siempre consideran toda la historia.
    - `almacen`: opcional, solo ese almacén (el saldo pasa a ser el del almacén). No numérico → 400.
    - `fecha_inicio`, `fecha_final`: opcionales, `YYYY-MM-DD` (si se manda una, van las dos). Lo anterior a `fecha_inicio` queda en `resumen.saldo_inicial`.
  - **Columnas del reporte → campo**:

    | Columna | Campo |
    |---|---|
    | Fecha | `fecha` |
    | Documento | `documento` (`DEVOLUCION_PROVEEDOR`, `RECEPCION`, `ORDEN_PRODUCCION`, `TRANSFERENCIA`, `AJUSTE`, `FACTURA`, `PEDIDO`, `MOVIMIENTO_MANUAL`) |
    | TM | `tm` (`ENTRADA`, `SALIDA`, `AJUSTE`, `TRANSFERENCIA`) |
    | Costo | `costo_unitario` |
    | Entradas | `entradas` |
    | Salidas | `salidas` |
    | Cómo afectó al almacén | `efecto` (`ENTRADA` / `SALIDA` / `SIN_CAMBIO`) + `saldo_almacen` (saldo del almacén después del movimiento) + `saldo` (saldo corrido del reporte) |
    | Almacén afectado | `almacen_codigo`, `almacen_nombre` |
    | Usuario | `usuario` |
    | Revalidación del costo | `costo_promedio` (promedio ponderado después del movimiento) |
    | Folio de referencia | `folio_referencia` |

  - **Notas**:
    - Una transferencia sale en **dos renglones**: salida del almacén origen y entrada al destino. Sin ubicaciones (picking), los almacenes salen de la transferencia.
    - **Devolución a proveedor (#1866)**: su SALIDA (al aplicarse) y la ENTRADA de su cancelación salen con `documento: "DEVOLUCION_PROVEEDOR"` y `folio_referencia` el folio de la devolución (antes `RECEPCION` con el folio de la recepción, que también llevan). Son de delta 0 (`efecto: "SIN_CAMBIO"`): lo rechazado nunca entró a la existencia. `origen_tipo`/`origen_folio`/`origen_id` siguen la misma regla (ver abajo).
    - El AJUSTE se muestra como entrada o salida por la diferencia contra la existencia anterior (de su evento de auditoría; si no hay evento, contra el saldo anterior).
    - Los movimientos por pedido sin ubicación no guardan almacén: salen con `almacen_id: null` y no aparecen al filtrar por `almacen`.
    - `resumen.existencia_sin_movimiento`: stock que se cargó sin movimiento (carga inicial). Se suma al `saldo_inicial` para que `saldo_final` = `existencia_actual`.
    - Hoy ningún flujo guarda costo en los movimientos (`costo_unitario` = 0), así que `costo_promedio` sale en 0 hasta que se capture costo.
    - Ordenado del más antiguo al más reciente, sin paginación (es un solo SKU). 2–3 consultas a BD.
  - **Ejemplos**:
    - `GET /api/v1/inventarios/movimientos/auxiliar/?q=camisa` → `opciones`
    - `GET /api/v1/inventarios/movimientos/auxiliar/?q=10500-100-M` → kardex
    - `GET /api/v1/inventarios/movimientos/auxiliar/?producto_variante=2282&almacen=1&fecha_inicio=2026-10-01&fecha_final=2026-10-31`
  - **Respuesta**:
    ```json
    {
      "variante": {"producto_variante_id": 2282, "sku": "5000201UNI", "sku_produccion": null, "descripcion": "GORRA LEGIONARIO CAQUI", "color": "CAQUI", "talla": "UNI", "activo": true},
      "opciones": [],
      "hay_mas": false,
      "resumen": {"saldo_inicial": "11800.0000", "total_entradas": "219.0000", "total_salidas": "27.0000", "saldo_final": "11992.0000", "existencia_actual": "11992.0000", "existencia_sin_movimiento": "11800.0000", "costo_promedio": "0.00", "total_registros": 29},
      "results": [
        {"movimiento_inventario_id": 315, "movimiento_detalle_id": 918, "fecha": "2026-10-26T18:47:43Z", "documento": "PEDIDO", "folio_referencia": "P-00102-2026", "tm": "SALIDA", "costo_unitario": "0.00", "entradas": "0.0000", "salidas": "1.0000", "efecto": "SALIDA", "saldo_almacen": "4000.0000", "saldo": "11991.0000", "almacen_id": 3, "almacen_codigo": "ALM-03", "almacen_nombre": "CORTE", "usuario": "Luis Alberto Ceja Chavez", "costo_promedio": "0.00", "observaciones": "Descuento automático por autorización de pedido P-00102-2026"}
      ]
    }
    ```

- **Reporte por tipo y rango**: `GET /api/v1/inventarios/movimientos/reporte-movimientos-periodo/`
- **Uso esperado en frontend**:
  - Seleccionar `tipo_movimiento`
  - Seleccionar `fecha_inicio`
  - Seleccionar `fecha_final`
  - Seleccionar `almacen_id` si se quiere filtrar un almacén específico
  - O usar la opción `TODOS LOS ALMACENES` dejando `almacen_id` vacío o sin enviarlo
  - Clic en buscar
  - Con la misma respuesta generar PDF
- **Query params**:
  - `tipo_movimiento`: opcional, `ENTRADA`, `SALIDA`, `AJUSTE`, `TRANSFERENCIA` o `TODOS`; sin mandarlo (o `TODOS`) trae los cuatro tipos juntos. Otro valor → `400 {"tipo_movimiento": ...}`.
  - `fecha_inicio`: requerido, formato `YYYY-MM-DD`
  - `fecha_final`: requerido, formato `YYYY-MM-DD`
  - `almacen_id` (alias `almacen`): opcional; si no se envía, el reporte incluye todos los almacenes visibles para el usuario. Mismas reglas que existencias (EC-822): primer alias no vacío, no numérico/`0`/negativo → `400 {"almacen": ...}`, ajeno o inexistente → `200` vacío.
  - `sku`: SKU exacto (de catálogo o de producción).
  - `producto_id` (alias `producto`), `usuario_id` (alias `usuario`), `ubicacion_id` (alias `ubicacion`, origen o destino): ids estrictos; no numérico/`0`/negativo → `400` con su clave.
  - `referencia`: folio exacto del documento de origen (sin distinguir mayúsculas): pedido, recepción, transferencia, picking, OP, factura o devolución a proveedor (su salida y la entrada de su cancelación, #1866); también los folios sintéticos `AJ-<id>`, `DEV-<id>` y `MOV-<id>`.
  - `q`: búsqueda libre; cada palabra debe estar en el SKU, el nombre del producto/variante, las observaciones o un folio.
  - `ordering`: `fecha`, `tipo`, `sku`, `producto`, `cantidad`, `costo_unitario`, `usuario`, `movimiento`, con `-` para descendente y separados por coma (`ordering=sku,-fecha`). Default `-fecha`. Otro valor → `400 {"ordering": ...}`.
  - Permiso `R-CORE-REPORTES` (también en `exportar/`) y fecha inexistente → `400`, igual que existencias.
  - `filtros` de la respuesta devuelve todos los filtros aplicados (`almacen_id`, `tipo_movimiento`, `sku`, `producto_id`, `usuario_id`, `ubicacion_id`, `referencia`, `q`).
- **Signo y costo por renglón**: `cantidad` sigue siendo la del renglón (en `AJUSTE`, la cantidad final contada). `cantidad_signed` es el efecto en el almacén de la fila: `+` entrada, `−` salida, en `AJUSTE` la diferencia (`cantidad_despues − cantidad_antes`; en ajustes viejos, el `delta` de la bitácora) y en `TRANSFERENCIA` depende del filtro: **sin `almacen_id` es `0`** (la pieza no sale de la empresa) y no cuenta en `neto_piezas`/`neto_costo`; **con `almacen_id`**, `−` si sale de ese almacén y `+` si entra, y así cuenta en el neto. `costo_total = cantidad_signed × costo_unitario`, con el mismo signo. Una ENTRADA o SALIDA **documental** (`cantidad_antes = cantidad_despues`: la de una devolución a proveedor y la de su cancelación, lo rechazado nunca entró) tiene `cantidad_signed` `0` y no cuenta en `neto_piezas`/`neto_costo` ni en las piezas de `por_tipo` (sí en `registros`), como en el kardex (#1709); su SALIDA sale en el almacén de su recepción, igual que la ENTRADA de la cancelación (antes no salía y la cancelación sumaba +N, #1866). Las transferencias traen además `almacen_origen_id`/`almacen_origen_nombre` y `almacen_destino_id`/`almacen_destino_nombre` (`null` en otros tipos).
- **Origen siempre lleno**: `origen_tipo` (`PEDIDO`, `RECEPCION`, `TRANSFERENCIA`, `AJUSTE`, `OP`, `PICKING`, `DEVOLUCION`), `origen_folio` y `origen_id`. Precedencia: devolución a proveedor (#1866: su SALIDA y la ENTRADA de su cancelación → `DEVOLUCION` con el folio y el id de la devolución, no los de la recepción) → recepción (`RECEPCION`; otra SALIDA de la recepción, p. ej. la reversa de calidad → `DEVOLUCION` con el folio de la recepción) → transferencia (`PICKING` con el folio del picking si la generó uno, si no `TRANSFERENCIA`) → despacho de WMS (`PICKING`, folio del picking) → OP (`folio_op`) → devolución de cliente (`DEV-<id>`) → pedido → factura sin pedido (`DEVOLUCION`, folio de la factura) → ajuste (`AJ-<id>`) → sin documento (`AJUSTE`, `MOV-<id del movimiento>`). Además: `recepcion_folio` y `op_folio` junto a los `*_id` de siempre.
- **Campos WMS y contables por renglón**:
  - `ubicacion_origen_id`/`_nombre` y `ubicacion_destino_id`/`_nombre` (además de `ubicacion_id`, la del lado de la fila). Las transferencias de picking no llevan ubicaciones: vienen en null.
  - `saldo_antes`/`saldo_despues`: existencia de la fila afectada (la ubicación, o el almacén si el renglón no trae ubicación: `saldo_nivel` = `UBICACION`/`ALMACEN`) guardada al mover; `saldo_negativo` si quedó < 0. Null en transferencias y en movimientos anteriores a esos campos.
  - `valor_antes`/`valor_despues`: esos saldos × el costo promedio antes y después del renglón (`HistorialCostoInventario`; sin cambio de costo, `costo_unitario`).
  - `cliente_id`/`cliente_nombre` (del pedido o la factura) y `proveedor_id`/`proveedor_nombre` (de la recepción o su OC).
  - `lote_id`: el modelo `Lote` aún no se captura, hoy viene null.
  - `categoria_inventario`: `MATERIA_PRIMA`, `EN_PROCESO` o `PRODUCTO_TERMINADO`. Almacén tipo `PROCESO` → en proceso; si no, el tipo del producto (`MP`/`PT`) y, sin tipo, el del almacén.
  - `factura_tipo` (`PROVEEDOR` en recepciones, `CLIENTE` por factura o pedido), `factura_id`, `factura_folio`, `factura_uuid` (CFDI de cliente). Canceladas no cuentan.
  - `poliza_id`/`poliza_folio`: póliza de esa factura (`Poliza.origen_tipo` `FacturaProveedor`/`Factura`). Los movimientos de inventario no generan póliza propia; hoy casi siempre null.
  - `motivo_ajuste_clave` del catálogo (ver abajo); `motivo_ajuste` sigue siendo el texto libre.
- **Resumen contable**: `resumen.por_categoria` y `resumen.por_motivo_ajuste`, cada uno `{registros, piezas, costo}` con signo (neto).
- **Catálogo de motivos de ajuste**: `GET /api/v1/inventarios/operaciones/motivos-ajuste/` → `[{clave, nombre}]` (`CONTEO`, `MERMA`, `DANO`, `CADUCIDAD`, `ROBO`, `ERROR_CAPTURA`, `CARGA_INICIAL`, `OTRO`). `POST operaciones/ajuste` acepta `motivo_clave` (desconocido → `400 {"motivo_clave": ...}` antes de escribir); sin él se infiere del texto de `motivo` y, si no coincide, `OTRO`. Los ajustes anteriores quedan en `OTRO`.
- **Rendimiento**: 2 consultas fijas (+1 solo si hay ajustes anteriores a `cantidad_antes`/`cantidad_despues`): alcance de almacenes (con las sucursales del usuario como subconsulta) y el detalle, que trae en la misma consulta tercero, tipo de producto, factura, póliza (índice `ix_poliza_origen`), historial de costo y el almacén de cada lado de la transferencia. Producción, ene 2025–nov 2026, mediana de 5: 918 renglones 1.04 s → 0.67 s (9 → 3 consultas); SALIDA 656 renglones 0.72 s → 0.40 s (7 → 2).
- **Resumen por tipo**: `resumen.por_tipo` trae `entradas`, `salidas`, `ajustes_positivos`, `ajustes_negativos` y `transferencias`, cada uno `{registros, piezas, costo}` (piezas y costo en valor absoluto; en transferencias, lo movido aunque su efecto sea 0). Con `almacen_id`, `transferencias` agrega `salientes` y `entrantes`, cada uno `{registros, piezas, costo}`. También `neto_piezas` y `neto_costo` (suma con signo) además de `total_movimientos`, `total_registros` y `total_cantidad`.
- **Rendimiento**: consultas fijas (alcance, almacenes, detalle y, solo si hay ajustes anteriores a `cantidad_antes`/`cantidad_despues`, la bitácora); los folios de origen se anotan en la misma consulta. Producción, oct–nov 2026: SALIDA 383 filas 3 → 4 consultas, 2.2 s → 0.7 s; `TODOS` 586 filas, 4 consultas, 0.7 s.
- **Ejemplo**:
  - `GET /api/v1/inventarios/movimientos/reporte-movimientos-periodo/?tipo_movimiento=SALIDA&fecha_inicio=2026-07-01&fecha_final=2026-07-31&almacen_id=1`
  - `GET /api/v1/inventarios/movimientos/reporte-movimientos-periodo/?tipo_movimiento=SALIDA&fecha_inicio=2026-07-01&fecha_final=2026-07-31`
  - `GET /api/v1/inventarios/movimientos/reporte-movimientos-periodo/?tipo_movimiento=TRANSFERENCIA&fecha_inicio=2026-07-01&fecha_final=2026-07-31`
- **Almacén de cada renglón (EC-820)**: el primero no nulo, en este orden; el mismo almacén filtra (alcance y `almacen`) y se muestra. Un renglón sin ningún almacén no sale.
  - `ENTRADA`: ubicación destino → `detalle.almacen` → recepción → ajuste.
  - `SALIDA`: ubicación origen → `detalle.almacen` → ajuste.
  - `AJUSTE`: ajuste.
  - `TRANSFERENCIA`: origen = ubicación origen → `transferencia.almacen_origen`; destino = ubicación destino → `transferencia.almacen_destino`.
- **Nota TRANSFERENCIA**:
  - Cada renglón incluye `transferencia_id` y `transferencia_folio`.
  - El reporte incluye la transferencia si el usuario tiene acceso al almacén de origen o al de destino, aunque el renglón no tenga ubicaciones (picking). Sale una sola fila por renglón: con el origen si está en alcance, si no con el destino.
  - Al crear una transferencia (WMS) se registra su `MovimientoInventario` (tipo `TRANSFERENCIA`), por lo que también aparece en el listado general de movimientos (`GET /api/v1/inventarios/movimientos/`).
- **Respuesta**:
  ```json
  {
    "tipo_movimiento": "SALIDA",
    "fecha_inicio": "2026-07-01",
    "fecha_final": "2026-07-31",
    "filtros": {
      "almacen_id": 1
    },
    "resumen": {
      "total_movimientos": 12,
      "total_registros": 18,
      "total_cantidad": "85.0000"
    },
    "resultados": [
      {
        "movimiento_inventario_id": 245,
        "movimiento_detalle_id": 810,
        "tipo_movimiento": "SALIDA",
        "fecha_movimiento": "2026-07-12T16:40:00Z",
        "almacen_id": 1,
        "almacen_codigo": "PT-MTY",
        "almacen_nombre": "Almacén PT Monterrey",
        "ubicacion_id": 5,
        "ubicacion_nombre": "Almacén PT Monterrey - A-1-1-1",
        "producto_id": 8275,
        "producto_variante_id": 2284,
        "sku": "GOR-CAZ-NEG-UNI",
        "producto_nombre": "GORRA CAZADOR - NEGRO - UNITALLA",
        "producto_base_nombre": "GORRA CAZADOR",
        "color": "NEGRO",
        "talla": "UNITALLA",
        "cantidad": "10.0000",
        "cantidad_signed": "-10.0000",
        "costo_unitario": "140.00",
        "costo_total": "-1400.00",
        "origen_tipo": "PEDIDO",
        "origen_folio": "PED-49",
        "origen_id": 49,
        "pedido_id": 49,
        "pedido_folio": "PED-49",
        "transferencia_id": null,
        "transferencia_folio": null,
        "recepcion_id": null,
        "recepcion_folio": null,
        "ajuste_inventario_id": null,
        "op_id": null,
        "op_folio": null,
        "usuario_id": 3,
        "usuario_nombre": "Desarrollo",
        "observaciones": "Salida por pedido autorizado",
        "comentarios": "Salida por pedido autorizado",
        "motivo_ajuste": null
      }
    ]
  }
  ```

- **Exportar a PDF o XLSX (EC-814)**: `GET /api/v1/inventarios/movimientos/reporte-movimientos-periodo/exportar/?formato=pdf|xlsx`
  - Mismos query params, filtros, alcance y 400 que el JSON (`fecha_inicio`, `fecha_final` requeridos; `tipo_movimiento` opcional/`TODOS`), con el reporte completo (sin `page`/`page_size`). `formato`: `pdf` (default) o `xlsx`; otro valor → `400 {"formato": ...}`.
  - Columnas PDF: Fecha (hora de México), Tipo, Producto, Almacén, Ubicación, Origen (tipo + folio), Cantidad (con signo), Costo Total (con signo), Usuario. XLSX agrega Folio y SKU en columnas propias. Resumen: `total_movimientos`, `total_registros`, el desglose por tipo (piezas y $) y el neto.
  - Archivo: `reporte-movimientos-{tipo|TODOS}-{almacén|todos}-{fecha_inicio}-a-{fecha_final}.{pdf|xlsx}` en `Content-Disposition: attachment`.

- **Historial valorizado de un SKU**: `GET /api/v1/inventarios/movimientos/historial-sku/?sku=&fecha_inicio=&fecha_final=&almacen_id=`
  - Permiso `R-CORE-REPORTES`. Alcance: el del auxiliar (empresa activa + sucursales permitidas; el superusuario, su empresa activa). SKU de otra empresa o inexistente → `404`; sin `sku` → `400 {"sku": ...}`.
  - `sku` (exacto) requerido. `fecha_inicio`/`fecha_final` opcionales (van juntas, mismas reglas que los reportes por periodo); sin ellas, toda la historia. `almacen_id` (alias `almacen`) opcional y estricto.
  - Cabecera: `producto` (`producto_id`, `producto_variante_id`, `sku`, `descripcion`, `producto_nombre`, `color`, `talla`, `activo`, `costo_promedio_actual`).
  - `saldo_inicial`: `{fecha (día anterior al rango), piezas, costo_unitario, valor}`, valuado al costo promedio vigente al inicio del rango.
  - `results` (paginado con `page`/`page_size`, 200 por página, orden cronológico): `fecha`, `tipo_movimiento`, `efecto`, `origen_tipo`, `origen_folio`, `origen_id`, `almacen_id/codigo/nombre`, `ubicacion_id`, `ubicacion_codigo`, `entrada`, `salida`, `costo_unitario`, `entrada_valor`, `salida_valor`, `saldo` (piezas corridas, del almacén si se filtró), `saldo_almacen`, `costo_promedio` (vigente después del renglón), `saldo_valor`, `usuario`, `notas`.
  - `totales`: `entradas`, `salidas`, `entradas_valor`, `salidas_valor`, `registros`.
  - `saldo_final`: `{fecha, piezas, costo_unitario, valor, existencia_actual, cuadra_con_existencia}`. `cuadra_con_existencia` compara el saldo final con `Existencia` cuando el rango llega a hoy (`null` si el rango cierra antes). El stock cargado sin movimiento entra en el saldo inicial, como en el auxiliar.
  - Mismo cálculo que `auxiliar/` (que ahora también trae `origen_tipo`, `origen_folio`, `origen_id` y `ubicacion_id` por renglón). Consultas fijas: 9 sin rango, ~14 con rango (costos al inicio y al cierre), sin importar cuántos movimientos tenga el SKU.
  - **Exportar**: `GET /api/v1/inventarios/movimientos/historial-sku/exportar/?formato=pdf|xlsx&sku=...` (mismos parámetros, sin paginar). Archivo `historial-sku-{sku}-{fecha_inicio}-a-{fecha_final|completo}.{pdf|xlsx}`.

- **Valuación al cierre (foto del inventario físico)**: `GET /api/v1/inventarios/existencias/valuacion-cierre/?fecha=YYYY-MM-DD&almacen_id=`
  - Permiso `R-CORE-REPORTES`; mismo alcance y filtros que `reporte-existencias-periodo` (`almacen`, `sucursal`, `producto`, `producto_variante` y sus alias `*_id`).
  - `fecha`: fecha de corte (hasta las 23:59:59 de México); por defecto hoy; futura → `400 {"fecha": ...}`.
  - Es el reporte de existencias con `fecha_inicio = fecha_final = fecha`, sin los renglones en cero: `results` (paginado, 200 por página) con `almacen_id/codigo/nombre`, `producto_id`, `producto_variante_id`, `sku`, `producto_nombre`, `color`, `talla`, `existencia`, `costo_unitario` (costo promedio vigente a la fecha de corte) y `costo_total`.
  - `resumen`: `{articulos, piezas, valor}`; `resumen_por_almacen`: lo mismo por almacén. Consultas fijas (11), las del reporte de existencias.
  - **Exportar**: `GET /api/v1/inventarios/existencias/valuacion-cierre/exportar/?formato=pdf|xlsx&fecha=...&almacen=...`; el almacén es obligatorio (como en el export de existencias). Archivo `valuacion-inventario-{almacén}-{fecha}.{pdf|xlsx}`.

### Operaciones de Inventario

Operaciones oficiales del módulo. Este es el flujo recomendado para modificar existencias.
**Nota de Seguridad**: Requiere permisos de escritura y valida scope de empresa/sucursal.

- **Entrada**: `POST /api/v1/inventarios/operaciones/entrada`
- **Salida**: `POST /api/v1/inventarios/operaciones/salida`
- **Ajuste**: `POST /api/v1/inventarios/operaciones/ajuste`

- **Body base**:

  ```json
  {
    "almacen": 1,
    "observaciones": "Movimiento manual",
    "items": [
      {
        "producto": 1,
        "cantidad": "5.0000",
        "ubicacion": 10,
        "lote": null,
        "serie": null
      }
    ]
  }
  ```

- **Reglas**:
  - `ENTRADA`: suma cantidad.
  - `SALIDA`: resta cantidad y puede llegar a `0`, pero nunca a negativo.
  - `AJUSTE`: reemplaza la cantidad final por el valor enviado.
  - El backend registra auditoría y también persiste en `MovimientoInventario` y `MovimientoInventarioDetalle`.
  - **SKU de muestra** (sin catálogo): en vez de `producto`/`producto_variante`, el item manda `sku_muestra` (el SKU de producción, el mismo `sku` que trae el renglón de muestra en `programar/`) o `variante_produccion` (su id). Ej.: `{"sku_muestra": "MP617-713-G", "cantidad": 5}`. La existencia queda en `Existencia.variante_produccion` (sin producto ni variante) y el movimiento en `MovimientoInventarioDetalle.variante_produccion`. El SKU debe ser de la empresa del almacén y estar activo; si no, `400 {"items": {"<n-1>": {"sku_muestra": ["SKU de muestra no encontrado."]}}}` (o `variante_produccion` si se mandó por id; forma de errores de renglón, #1590). No se combina con `producto`/`producto_variante` en el mismo item. Aplica igual a salida y ajuste.
  - **Autocompletado**: `GET /api/v1/inventarios/skus-muestra/?search=<texto>` busca en el SKU de muestra o en el folio del pedido (contiene, sin mayúsculas), máximo 10, de la empresa del usuario. Sin `search` → `[]`. Cada resultado: `{"variante_produccion": 80, "sku_muestra": "MP617-713-G", "pedido_folio": "P-00058-2026", "nombre": "...", "talla": "G"}`. Una sola consulta.
  - En `GET /existencias/` una existencia de muestra trae `variante_produccion` (id) y `producto_info` con `id: null`, `nombre`, `sku`, `color`, `talla` y `es_muestra: true`.

---

### Costo de inventario (#809)

Cada movimiento de inventario guarda en su renglón (`costo_unitario`, en MXN) el costo con el que se movió. El método es **costo promedio ponderado** por empresa y artículo (producto sin variante, variante o SKU de muestra).

| Movimiento | Costo del renglón | ¿Cambia el promedio? |
|---|---|---|
| Recepción de OC | `importe ÷ cantidad` del renglón de la OC (con descuento), × `tipo_cambio` de la OC si no es MXN | Sí |
| Entrada de producto terminado de una OP (recepción contra OP) | materiales consumidos por la OP ÷ piezas + `costo_maquila_unitario` | Sí |
| Consumo de insumos de OP, salida por pedido, redescuento por factura, salida o ajuste a la baja | promedio vigente | No |
| Reintegro, devolución, entrada manual o ajuste a la alza | promedio vigente | No |
| Transferencia entre almacenes | promedio vigente | No |

- **Fórmula:** `nuevo = (existencia_previa × promedio + cantidad × costo) / (existencia_previa + cantidad)`. La existencia previa es la de todos los almacenes de la empresa.
- **Arranque:** el inventario que ya existía no tenía costo. La primera entrada valorada fija el promedio de ese artículo, y desde ahí se pondera con toda la existencia.
- **Sin costo conocido** (OC en otra moneda sin `tipo_cambio`, OP sin materiales costeados ni maquila, precio 0): la entrada suma existencia sin mover el promedio.
- **Historial:** cada cambio del promedio queda registrado con fecha, costo anterior, costo nuevo, cantidad y costo de la entrada, y el movimiento que lo causó.

#### `GET /api/v1/inventarios/costos/`

Costo promedio vigente por artículo, paginado con `limit`/`offset`. Filtros opcionales: `producto`, `producto_variante`, `variante_produccion`. Exige `R-CONTABILIDAD` (superusuario y admin de empresa pasan); sin él → `403`. Cada usuario ve solo su empresa.

```json
{"id": 1, "empresa": 1, "producto": 11860, "producto_variante": null, "variante_produccion": null,
 "producto_nombre": "AMBASSADOR", "sku": null, "costo_promedio": "100.04979253", "actualizado_en": "2026-11-07T15:10:58-06:00"}
```

#### `GET /api/v1/inventarios/costos/{id}/historial/`

Cambios del promedio, el más reciente primero (paginado). Mismo permiso. Otro artículo o empresa → `404`.

```json
{"id": 2, "fecha": "2026-11-07T15:10:58-06:00", "origen": "RECEPCION_OC",
 "costo_anterior": "100.00000000", "costo_nuevo": "100.04979253", "diferencia": "0.04979253",
 "existencia_previa": "6015.0000", "cantidad_entrada": "10.0000", "costo_entrada": "130.00000000",
 "movimiento_detalle": 1139, "movimiento": 494}
```

`origen`: `RECEPCION_OC` o `PRODUCCION`, que son las entradas que mueven el promedio.

#### Campos nuevos para capturar el costo

- **OC — `tipo_cambio`** (pesos por unidad de la moneda): se manda en el encabezado de `POST/PUT .../ordenes/onboarding/` y se devuelve en la OC. Es **obligatorio si la moneda no es MXN**: si falta → `400 {"tipo_cambio": "La orden está en USD: captura el tipo de cambio (pesos por USD)."}`. En MXN no lleva: queda `null`, y uno con valor → `400 {"tipo_cambio": "La orden está en MXN: no lleva tipo de cambio."}` sin escribir nada (#1857; antes se descartaba en silencio). `null`, `""` o no mandarlo pasan; al cambiar una OC de otra moneda a MXN el que tenía se limpia. Las 3 OC en USD que ya existían piden el tipo de cambio la próxima vez que se editen y al autorizarlas (`aceptar/`, #1853).
- **OP — `costo_maquila_unitario`** (MXN por pieza, `>= 0`, opcional): se captura en `PATCH /api/v1/produccion/orden-produccion/{id}/`. Es el costo de confección, externa con maquilero (`centro_confeccion`) o interna de LAZZAR. Debe estar capturado **antes de recibir** el producto terminado.

## 🏷️ 9. Catálogo de Productos

Gestión de productos, variantes, y catálogos auxiliares (Tallas, Colores, Categorías).

**Base URL**: `/api/v1/catalogo/`

### Productos

Entidad principal que agrupa las variantes. Contiene la información general (nombre, descripción, categoría, impuestos).

- **Listar**: `GET /api/v1/catalogo/producto/`
  - `q` (opcional): busca por coincidencia parcial en `nombre`, `codigo` o `cod_proscai`. Un byte nulo es `400` (EC-987).
  - `tipo_id` (opcional): filtra por `TipoProducto`. Uno o varios ids (repetido o separado por comas), enteros positivos, máx. 500; vacío no filtra; un id inválido (`x`, `0`, `1,`) → `400` (EC-896: antes `int()` y el mensaje `Must be an integer.`).
  - `categoria_producto` (opcional, EC-896): uno o varios ids de categoría, con las mismas reglas que `tipo_id` (máx. 500). Una categoría de otra empresa o inexistente responde lista vacía.
  - `linea` (opcional): filtra por la línea de su categoría (`INDUSTRIAL`, `EMPRESARIAL`, `ROPA_FRIO`, `EJECUTIVO`, `SERVICIOS`, `EPP`, `OTROS`). Acepta varios (repetido o separado por comas) y no distingue mayúsculas; `SIN_LINEA` = categoría con línea vacía (materia prima) o producto sin categoría; vacío no filtra; otro valor → `400` (#922, #923).
  - `es_compras` (opcional): `true`/`false`. Filtra el catálogo oficial de compras; otro valor → `400`.
  - `precio_base_min` / `precio_base_max` (opcionales, EC-896): rango de `precio_base`, mínimo inclusivo y máximo exclusivo (como los rangos del listado de pedidos). Decimal con 2 decimales como máximo; inválido → `400 {"precio_base_min": ["..."]}` (lista con un mensaje, como los demás filtros; #1627). Un producto sin precio no cae en ningún rango. Misma regla que los importes del listado de pedidos (`nucleo.listados.filtrar_rango`).
  - `con_cod_proscai` (opcional, EC-896): `true` = con código Proscai, `false` = sin él (vacío o sólo espacios); otro valor → `400`.
  - `limit` / `offset` (opcionales, EC-886): sin `limit`, el arreglo plano de siempre; con él, `{count, next, previous, results}` (tope 500).
  - `ordering` (opcional): lista blanca con desempate por `id`; incluye `categoria_producto__nombre` y `categoria_producto__linea` (EC-896) además de `categoria_producto` (por id). Los NULL van al final en ambas direcciones (`OrdenamientoNullsAlFinal`): los productos sin categoría, sin `codigo` o sin `precio_base` cierran la lista también en orden descendente.
  - Los filtros sólo se aplican al listado: en detalle, edición y baja se ignoran (EC-896; antes un `?q=` en `GET /producto/{id}/` podía dar `404`). `selector/` comparte `tipo_id`, `categoria_producto`, `linea`, `es_compras` y `q`, pero no los de precio ni `con_cod_proscai`; con `?ids=` ignora todos.
- **Selector**: `GET /api/v1/catalogo/producto/selector/` (EC-886), siempre `{count, next, previous, results}` (`limit` 50 por omisión, tope 500); sólo productos activos, salvo con `?ids=` (máx. 500), que regresa esos de la empresa aunque estén inactivos.
  - Cada fila: `id, nombre, codigo, cod_proscai, descripcion, activo, unidad_id, unidad_nombre, unidad_abreviatura, tipo, categoria_producto`.
  - `cod_proscai` (EC-1055): código Proscai del producto, siempre cadena sin espacios alrededor; `""` cuando no tiene o sólo tiene espacios (lo mismo que `con_cod_proscai=false`), nunca `null`. En el catálogo oficial `codigo` es `null` y `cod_proscai` es lo que distingue a los homónimos; no es único entre todos los productos (los de desarrollo pueden repetirlo), así que para distinguir conviene mostrar `codigo` y `cod_proscai` cuando existan.
  - `q`: coincidencia parcial sin distinguir mayúsculas en `nombre`, `codigo`, `cod_proscai` y `descripcion` (ésta sólo en el selector).
- **`es_compras`** (bool, default `false`): marca el producto (MP o PT) como parte del catálogo oficial de compras. Se lee y se escribe en `POST`/`PATCH`.
- **`tipo` es opcional** (`null` = sin tipo); si se manda debe estar activo (`400` si no). El tipo es del producto, no de la variante.
- **Qué código se muestra** (#1689, EC-1056): `codigo` y `cod_proscai` pueden ser distintos (p. ej. `60001` / `1FE00-NEG`), y hay dos reglas a propósito, cada una en `catalogo.models.Producto`:
  - **Documentos y etiquetas** (`identificador`): `codigo` y, si está vacío, `cod_proscai`. Es el `IdentificationNumber` del CFDI; en las etiquetas RFID de producto, el código impreso (`COD:`/`CODIGO:`) y el código de barras (`cod_proscai` sigue en su línea `PROSCAI:` cuando es distinto); en las de variante, la línea `COD:`; y el texto de `wms/etiquetas-rfid/buscar/` para un producto sin variantes.
  - **Compras y producción** (`clave_material`): `cod_proscai` y, si está vacío, `codigo`: la clave de Proscai que reconoce el operario. Es `material_codigo` de `compras/necesidades/` y de `agrupadas/`; en pre-órdenes, el `sku` de una línea de compra sin variante y el `codigo` de los materiales, el `codigo` de `catalogo-resurtido/` y el `sku` de un producto en `disponibilidad/`; y el `codigo` de `habilitacion`/`habilitacion_con_desperdicio` en el detalle de la OP.
  - En las dos, un código con sólo espacios cuenta como vacío y el que se usa sale sin espacios alrededor; sin ninguno, cada salida conserva su respaldo (`""`, `null`, el id o `PROD-<id>`). Los campos `codigo` y `cod_proscai` del producto se publican tal cual.
- **Respuesta**:
  ```json
  [
    {
      "id": 1,
      "empresa": 1,
      "categoria_producto": 2,
      "unidad_medida": 1,
      "impuesto": 1,
      "sat_prodserv": 5,
      "sat_unidad": 3,
      "nombre": "Camiseta Básica",
      "descripcion": "Camiseta de algodón 100%",
      "tipo": "Producto Terminado",
      "activo": true,
      "created_at": "2024-02-01T09:00:00Z",
      "updated_at": "2024-02-01T09:00:00Z"
    }
  ]
  ```
- **Crear**: `POST /api/v1/catalogo/producto/` — si mandas `categoria_producto`, el servidor genera `codigo` solo (mismo correlativo que `/onboarding/`); cualquier `codigo` que mandes en el body se ignora. Sin `categoria_producto`, `codigo` queda `null`.
- **Editar**: `PATCH /api/v1/catalogo/producto/{id}/`
- **Eliminar**: `DELETE /api/v1/catalogo/producto/{id}/`

### Variantes de Producto

Gestiona las combinaciones específicas (SKU, color, talla, precio).

- **Listar**: `GET /api/v1/catalogo/producto-variante/`
  - `q` (opcional): busca por coincidencia parcial en `sku`, `cod_proscai` (propio o del producto), `nombre` de la variante o `nombre` del producto. Un byte nulo es `400` (EC-987).
  - `con_bom` (opcional, `true`/`false`): solo variantes con un BOM activo.
  - `producto`, `color`, `talla` (opcionales, EC-896): uno o varios ids (repetido o separado por comas, máx. 500), enteros positivos; vacío no filtra; un id inválido → `400`. Un producto de otra empresa responde lista vacía; una variante sin talla no coincide con ningún `talla`.
  - `activo` (opcional, EC-896): `true`/`false`; sin él salen activas e inactivas, como siempre. Otro valor → `400`.
  - `precio_base_min` / `precio_base_max` (opcionales, EC-896): rango de `precio_base`, mínimo inclusivo y máximo exclusivo; inválido → `400 {"precio_base_max": ["..."]}`.
  - `limit` / `offset` (opcionales, EC-886): sin `limit`, el arreglo plano de siempre; con él, `{count, next, previous, results}` (tope 500). Orden por defecto `-id`; `ordering` con lista blanca (`sku`, `producto__nombre`, `color__nombre`, `talla__nombre`, `precio_base`, `activo`, …) y desempate por `id`.
  - Los filtros sólo se aplican al listado: en detalle, edición y baja se ignoran (EC-896). `selector/` comparte `con_bom`, `producto`, `color`, `talla` y `q`, pero no `activo` ni los de precio (sólo ofrece activas); con `?ids=` ignora todos.
- **Códigos Proscai** (#1683): el listado, el detalle, `selector/`, la respuesta de `onboarding/` y el `producto_variante` del detalle de OP publican tres, de sólo lectura (en `POST`/`PATCH` se ignoran) y siempre cadena (`""` sin código):
  - `cod_proscai`: el del **producto**, no el de la variante. Alias de compatibilidad (así lo lee el front desde EC-1054); no cambia de significado.
  - `producto_cod_proscai`: el mismo valor, con nombre explícito.
  - `variante_cod_proscai`: el propio de la variante. En el catálogo oficial es igual al SKU (lo guarda `onboarding/`, EC-1057); en el de desarrollo `onboarding/` no lo llena.
  - `?ordering=cod_proscai` ordena por el de la variante (`variante_cod_proscai`); `?ordering=producto__cod_proscai`, por el del producto.
- **Respuesta**:
  ```json
  [
    {
      "id": 101,
      "producto": 1,
      "empresa": 1,
      "color": 3,
      "talla": 2,
      "sku": "CAM-BAS-NEG-M",
      "precio_base": "150.00",
      "activo": true
    }
  ]
  ```
- **Crear**: `POST /api/v1/catalogo/producto-variante/` — rechaza (`400`) si `talla` no está permitida para la categoría del `producto` (ver `CategoriaProductoTalla` abajo); sin categoría en el producto, no hay restricción.
- **Editar**: `PATCH /api/v1/catalogo/producto-variante/{id}/` — misma validación si cambias `producto` o `talla`.
- **SKU repetido (#1949)**: si otra variante de la empresa ya tiene ese `sku`, alta y edición responden `400 {"sku": ["..."]}`. Antes, `500`.
- **Eliminar**: `DELETE /api/v1/catalogo/producto-variante/{id}/`

### Onboarding de Alta (SKU simplificado)

Flujo guiado para que producción dé de alta un Producto y su(s) variante(s) (SKU) con el mínimo de campos posible — el resto se infiere en el servidor. Dos pasos.

**Permiso para dar de alta**: aplica a `POST producto/`, `POST producto/onboarding/`, `POST producto-variante/` y `POST producto-variante/onboarding/`.

- Se exige `C-PRODUCCION-OP` **o** `C-CONFIGURACION`. El superusuario y el admin de empresa pasan siempre.
- Sin ninguno de los dos, responde `403`. `R-PRODUCCION` sola ya no alcanza.
- Leer, editar y dar de baja no cambian.
- El alta de catálogo desde pedidos especiales (planeación) sigue su propio permiso.

**Paso 1 — Producto**: `POST /api/v1/catalogo/producto/onboarding/`
- Body: `{ "nombre", "tipo", "categoria_producto", "precio_base" }` — sin `descripcion`.
- El servidor infiere `codigo` (correlativo por categoría: prefijo = `categoria_producto.codigo` + consecutivo con ceros a la izquierda hasta llenar 5 caracteres, ej. categoría `"100"` → `"10000"`, `"10001"`, `"10002"`...) y `unidad_medida` (la que tenga configurada la categoría, si tiene).
- `empresa` se autoasigna al usuario autenticado; `categoria_producto` debe pertenecer a esa empresa (`400` si no).
- Respuesta: el `Producto` completo, ya con `id` y `codigo` asignados — listo para el paso 2.

**Preview del código antes de crear**: `GET /api/v1/catalogo/producto/siguiente-codigo/?categoria_producto={id}`
- Respuesta: `{ "codigo": "10002" }`.
- Solo lectura, no reserva nada. El valor real se recalcula (con lock, dentro de la misma transacción del INSERT) al momento del `POST /onboarding/`, así que puede avanzar si otra alta ocurre entre el preview y el submit — úsalo solo como referencia visual, no lo mandes de vuelta al crear.

**Paso 2 — Variante (SKU)**: `POST /api/v1/catalogo/producto-variante/onboarding/`
- Body: `{ "producto", "color", "talla", "precio_base" }`.
- El servidor arma el SKU:
  - Producto con `codigo` (desarrollo): `codigo_producto-codigo_color-talla.nombre` (ej. `"10000-70-CH"`).
  - Producto sin `codigo` y con `cod_proscai` (catálogo oficial, EC-1057): `cod_proscai` + `color.cod_proscai` + `talla.cod_proscai`, sin separador, igual que los SKU cargados de Proscai (ej. `"A00007MAR2XC"`, `"B00066M/RM"`). La variante guarda ese SKU también en su `cod_proscai`, que la API publica como `variante_cod_proscai` (el `cod_proscai` de la respuesta es el del producto, #1683). Si el color o la talla no tienen clave Proscai, `400` bajo `color`/`talla`.
  - Sin `codigo` ni `cod_proscai`: `400` bajo `producto`.
- Valida que la `talla` esté permitida para la categoría del `producto` (tabla puente `CategoriaProductoTalla`, ver abajo) — si no está permitida, `400`. Si la categoría no tiene ninguna talla configurada, **cualquier** talla se rechaza hasta que se configure.
- Rechaza (`400` bajo `sku`) si ya hay una variante del producto con ese color y talla (en cualquier formato de SKU) o si el SKU resultante ya existe, también cuando otra alta lo gana a la vez.
- Las claves Proscai de color y talla (`cod_proscai` en `/catalogo/color/` y `/catalogo/talla/`) las llenó `catalogo/0040` desde los SKU oficiales; un color nuevo del catálogo oficial necesita la suya antes de su primera variante. **Sin clave, color y talla dan `null`** (#1700), no `""` como `producto/` y su selector (ver arriba): al escribir, la clave se guarda sin espacios y en mayúsculas, y vacía o con solo espacios queda `null`. Ese `null` es el que deja varias filas sin clave bajo las restricciones únicas parciales `uq_color_cod_proscai`/`uq_talla_cod_proscai`, por eso no se unifica a `""`. Para saber si algo tiene clave, trata `""` y `null` igual.
- `empresa` se toma de `producto.empresa` (no del usuario que hace la petición).
- `producto` debe pertenecer a la empresa del usuario (`400` si no, salvo superusuario).

### Catálogos Auxiliares

Todos soportan CRUD estándar (`GET`, `POST`, `PATCH`, `DELETE`).

- **Tipos de Producto**: `/api/v1/catalogo/tipo-producto/` — `{id, codigo, nombre, activo}` (MP, PT, SERVICIO, COMPRAS). Global; el listado trae los activos y `?activo=false` las bajas; el detalle ve ambos y `PATCH {"activo": true}` reactiva (#907). `nombre` es obligatorio (#909) y el alta nace activa: `activo` se ignora en el `POST` (#908). Sólo el superusuario escribe (`403` el resto); `DELETE` = baja lógica. La regla de Producto Terminado se resuelve por `codigo=PT`, no por id (#910).
- **Categorías**: `/api/v1/catalogo/categoria-producto/` — `linea` agrupa las categorías (valores arriba; vacía = materia prima), `?linea=` filtra con las mismas reglas que en productos (`SIN_LINEA` = línea vacía); no cambia SKU, tallas ni procesos. Escriben sólo el admin de empresa y el superusuario (`403` el resto, #921); `DELETE` = baja lógica, no toca sus productos (#920). Incluye `unidad_medida` (FK opcional, la que hereda `Producto` en el onboarding) y `tallas` (M2M vía `CategoriaProductoTalla`: qué tallas son válidas para productos de esta categoría; se administra desde el admin de Django, inline en cada categoría). Una categoría sin tallas no acepta ninguna en catálogo, muestras ni alta en catálogo de pedidos especiales (#927). Una empresa nueva **no** recibe categorías: cada empresa da de alta las suyas por este endpoint y captura `linea` en el `POST`. Las ejecutivas 110/111/206 y la línea de las existentes solo las creó la migración `catalogo/0033` para las empresas que ya tenían la categoría base; su reversa es `noop` a propósito (borrarlas podría arrastrar productos) (#924).
- **Colores**: `/api/v1/catalogo/color/` — incluye `pantone` (opcional). Global: sólo el superusuario escribe (`403` el resto); `DELETE` = baja lógica (#914).
- **Tallas**: `/api/v1/catalogo/talla/` — en orden canónico (`talla_sort_key`) salvo `?ordering=`. `?categoria_producto={id}` (opcional) filtra solo las tallas permitidas para esa categoría (via `CategoriaProductoTalla`); sin el parámetro regresa todas.
  - `?activo=` (#1831, sólo el listado): sin él o `true`, sólo las activas (lo de siempre, para los selectores de captura); `todos`, el catálogo completo con las inactivas **en su lugar canónico** (p. ej. `XCH` dada de baja entre `2XCH` y `CH`), para ordenar las tallas que ya no están en el catálogo pero siguen en existencias, lecturas RFID o variantes; `false`, sólo las inactivas; `1`/`0` = `true`/`false`; otro valor → `400 {"activo": ["Debe ser true, false o todos."]}`. Se combina con `categoria_producto`. La fila no trae `activo`: las inactivas son las que faltan en la lista sin parámetro. El detalle y las escrituras de una talla inactiva siguen en `404`.

**Convención de tallas por categoría** (para dar de alta categorías nuevas — configurar en el admin, inline de `CategoriaProducto`):
- **Ropa de letra** (blusa, camisa, playera, chamarra, sudadera, vestido, etc.): `2XCH, XCH, CH, M, G, XG, 2XG, 3XG, 4XG, 5XG, 6XG`.
- **Pantalón/bermuda/short** (cintura): `28, 30, 32, 34, 36, 38, 40, 42, 44, 46, 48, 50`.
- **Calzado** (botas, tenis, zapatos): `1, 3, 5, 7, 9, 11, 13, 15, 17, 19, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31`.
- **Todo lo demás** (accesorios, EPP, telas, avíos, hogar — sin talla real): `UNI` únicamente.

Una categoría sin ninguna talla configurada rechaza el alta de variante por completo (ver arriba) — cualquier categoría nueva necesita al menos una fila en `CategoriaProductoTalla` antes de poder usarse en `/producto-variante/onboarding/`.

---

## 👤 Terceros

### Clientes en Mesa de Control

- **Endpoint**: `GET /api/v1/terceros/clientes/` (y `{id}/`) desde EC-1049, con paginación, `?search=` y `?ordering=` (ver "Mismo modo servidor en ventas y clientes (EC-757)"). `GET /terceros/clientes-mesa-control/` quedó obsoleto en EC-1048 y se quitó en #1764: responde `404`. El listado y el detalle traen, además de los campos del cliente:
  - `fecha_ultima_compra`: fecha ISO (`"2026-10-28"`, hora local) de creación (`created_at`) del pedido más reciente del cliente que sea **venta real** — activo, de la empresa del cliente, y que no sea `tipo_pedido` MUESTRA ni PEDIDO DE ERROR ni esté en `estatus` BORRADOR, POR AUTORIZAR o CANCELADO (EC-830) — o `null` si no tiene ninguna venta real. Columna "Última Compra". Se calcula en la misma consulta del listado. La regla vive en `ventas.scope.pedidos_venta_real` y es la misma de la herramienta `get_last_cliente_compra` del asistente. La anotación es una sola (`ventas.scope.anotar_fecha_ultima_compra`, EC-853).

### Selector de clientes (EC-1141)

- **Endpoint**: `GET /api/v1/terceros/clientes/selector/`, para los selectores de cliente con búsqueda en servidor (filtros de Facturación, CxC, notas de crédito, cobros…). Contrato de los `selector/`: `q` (cada una de sus primeras 10 palabras, el resto se ignora, en `nombre`, `razon_social`, `rfc` o `clave`, sin distinguir mayúsculas), `limit` (50 por omisión, máx. 500), `offset` e `ids`, siempre `{count, next, previous, results}`. Fila: `{id, nombre, razon_social, rfc, clave, activo}`, en orden `nombre, id`. `?activo=`: sin él, `true` o `1`, sólo activos; `false`/`0`, sólo dados de baja; `todos`, ambos; otro valor → `400`. Con cualquiera de ellos rige el mismo alcance.
- **Alcance**: el del listado (`clientes_visibles`): empresa activa, superusuario incluido; quien no es superusuario, admin de empresa, Mesa de Control ni Contabilidad (por departamento) sólo ve sus clientes asignados (`vendedores`). `ids=1,2` resuelve lo ya elegido sin `q` ni `activo`, también dados de baja (`activo: false`), pero nunca uno fuera de ese alcance.
- **Permisos**: los del listado (`CODIGOS_CLIENTES`) más `R-CONTABILIDAD-FACTURACION` (`CODIGOS_CLIENTES_SELECTOR`); sin ninguno, `403`. CxC y cobros ya entran por `R-CONTABILIDAD-CXC`, y notas de crédito y pagos por `R-CONTABILIDAD`. El listado, el detalle y los KPIs de `/terceros/clientes/` siguen sin `R-CONTABILIDAD-FACTURACION`.

### Detalle de Cliente (con resumen comercial)

- **Endpoint**: `GET /api/v1/terceros/clientes/{id}/`
- Trae todos los campos del cliente (los mismos de siempre) **más** un bloque `resumen_comercial` con el historial de pedidos/cotizaciones del cliente — pensado para que el vendedor vea de un vistazo "qué tanto me ha comprado este cliente" al abrir su ficha.
- **Solo aparece en el detalle** (`retrieve`), no en el listado (`GET /clientes/`) — evita disparar una consulta de agregación por cada fila de una lista.
- El resumen se calcula sobre los pedidos/cotizaciones del cliente ya visibles para el usuario (el cliente en sí ya pasó por el aislamiento multi-tenant de `get_queryset`); no requiere parámetros adicionales.
- **Respuesta**:
  ```json
  {
    "id": 1,
    "empresa": 73,
    "vendedores": [4, 9],
    "razon_social": "COMERCIALIZADORA EJEMPLO SA DE CV",
    "nombre": "Comercializadora Ejemplo",
    "rfc": "CEJ850101AAA",
    "correo": "compras@ejemplo.mx",
    "telefono": "5512345678",
    "...": "resto de campos del cliente, sin cambios",
    "resumen_comercial": {
      "total_pedidos": 12,
      "total_cotizaciones": 15,
      "pedidos_por_estatus": {
        "BORRADOR": 1,
        "EN PROCESO": 3,
        "AUTORIZADA": 2,
        "CANCELADO": 1
      },
      "montos_por_moneda": [
        { "moneda": "MXN", "total": "125340.50" }
      ],
      "ultimo_pedido": {
        "id": 88,
        "folio": "PED-000088",
        "fecha": "2026-08-01T10:00:00Z",
        "estatus": 4,
        "estatus_display": "EN PROCESO",
        "gran_total": "10500.00",
        "moneda": "MXN"
      },
      "pedidos_recientes": [
        {
          "id": 88,
          "folio": "PED-000088",
          "fecha": "2026-08-01T10:00:00Z",
          "estatus": 4,
          "estatus_display": "EN PROCESO",
          "gran_total": "10500.00",
          "moneda": "MXN"
        }
      ]
    }
  }
  ```
- Notas para el front:
  - `total_pedidos` cuenta todos los pedidos no borrados del cliente (incluye cancelados); `pedidos_por_estatus` desglosa cuántos hay en cada estatus (usa las mismas etiquetas de `Pedido.CHOICES_ESTATUS`: BORRADOR, POR AUTORIZAR, AUTORIZADA, EN PROCESO, CANCELADO) — útil para mostrar chips/badges.
  - `montos_por_moneda` **excluye pedidos CANCELADO** (no se sumaron a la venta real) y viene separado por moneda por si el cliente compra en más de una — no asumas que solo hay un elemento en el arreglo.
  - `ultimo_pedido` es `null` si el cliente no tiene pedidos todavía; si existe, es el mismo objeto que aparece primero en `pedidos_recientes`.
  - **Importes (EC-784)**: misma regla que el listado y el detalle de pedidos (contabilidad de ventas **o** de compras). `resumen_comercial` trae `"puede_ver_importes": true|false`; sin permiso **no viene** `montos_por_moneda` y se omite `gran_total` de `pedidos_recientes[]` y de `ultimo_pedido`. Conteos, folios, fechas y estatus no cambian. El front debe tolerar la ausencia de esas claves y decidir con `puede_ver_importes`.
  - **Cartera (EC-789)**: `cartera` la ven superusuario, admin de empresa y Contabilidad (`R-CONTABILIDAD` o departamento) en cualquier cliente; el resto, solo en sus clientes asignados (`vendedores`). Si no, `"cartera": null` y `"puede_ver_cartera": false`.
  - `pedidos_recientes` trae como máximo los 5 pedidos más nuevos (por fecha de creación), pensado para una mini-tabla o timeline en la ficha del cliente — no es un listado paginado; si se necesita el historial completo, usar `GET /api/v1/ventas/pedidos/?cliente={id}`.

### KPIs de Clientes (EC-422)

- **Endpoint**: `GET /api/v1/terceros/clientes/kpis/`. Sin query params: cualquiera responde `400`.
- **Facturación y cartera (EC-789)**: `ventas_por_cliente` y `cartera_antiguedad` cubren todos los clientes visibles solo si `puede_ver_cartera_de_todos` es `true` (superusuario, admin, Contabilidad); para los demás (Mesa de Control incluida), solo sus clientes asignados.
- Facturas, pedidos y CxC cuentan solo si son de la **misma empresa que su cliente**; un documento de otra empresa que apunte al cliente no entra.
- Alcance = mismo que el listado de clientes (`clientes_visibles`): un vendedor normal solo ve KPIs de **sus propios clientes** (M2M `vendedores`); Mesa de Control/`is_admin_empresa`/superuser ven toda la empresa.
- Solo **4 de 5 KPIs son reales**. `reclamos_devoluciones` viene `"disponible": false` — `Devolucion`/`Entrega` no registran cantidad de piezas, solo los FKs.

```json
{
  "generado_en": "2026-10-08T15:00:00Z",
  "ventas_por_cliente": {
    "disponible": true,
    "criterio": "Facturas Emitidas y activas.",
    "por_moneda": [
      {
        "moneda": "MXN", "total_facturado": "185000.00", "total_clientes_facturados": 12,
        "top_clientes": [
          { "cliente_id": 7, "cliente_nombre": "Comercializadora Ejemplo", "monto": "52000.00", "pct_del_total": 28.1, "pct_acumulado": 28.1 }
        ]
      }
    ]
  },
  "clientes_activos": {
    "disponible": true, "total": 40, "activos": 22, "inactivos": 18, "pct_activos": 55.0, "ventana_dias": 90,
    "drill_down": {
      "activos": [{ "cliente_id": 7, "cliente_nombre": "Comercializadora Ejemplo" }],
      "inactivos": [{ "cliente_id": 9, "cliente_nombre": "Otro Cliente" }],
      "activos_truncado": true, "inactivos_truncado": false
    }
  },
  "clientes_nuevos": {
    "disponible": true,
    "criterio": "Clientes dados de alta en el mes en curso (hora del centro de México); no exige compras ni cuenta los dados de baja.",
    "total": 2, "mes": "2026-11", "desde": "2026-11-01", "hasta": "2026-11-30"
  },
  "reclamos_devoluciones": {
    "disponible": false,
    "motivo": "Devolucion/DevolucionDetalle no registran cantidad de piezas (solo los FKs); Entrega tampoco, así que no hay piezas devueltas ni piezas embarcadas que dividir."
  },
  "cartera_antiguedad": {
    "disponible": true,
    "total_cuentas_vencidas": 9,
    "por_moneda": [
      {
        "moneda": "MXN", "saldo_total_vencido": "45000.00", "total_cuentas_vencidas": 9,
        "buckets": {
          "0_30": { "total": 4, "monto": "18000.00" },
          "31_60": { "total": 3, "monto": "15000.00" },
          "60_mas": { "total": 2, "monto": "12000.00" }
        }
      }
    ],
    "sin_vencimiento": [{ "moneda": "MXN", "total": 2, "monto": "772952.24" }],
    "drill_down": [
      { "id": 55, "cliente_id": 7, "cliente__nombre": "Comercializadora Ejemplo", "saldo": "5000.00", "fecha_vencimiento": "2026-09-15", "moneda": "MXN", "dias_vencida": 23 }
    ],
    "drill_down_total": 9, "drill_down_truncado": false
  }
}
```

- **Montos por moneda** (#370): nunca se suman monedas distintas; cada bloque trae su `moneda`.
- `ventas_por_cliente`: `Factura` con `activo=true` y estatus **`Emitida`** (los borradores y cancelados no cuentan). `top_clientes` = los 5 de mayor facturación de esa moneda, con `pct_acumulado` listo para un Pareto.
- `clientes_activos`: "activo" = al menos un `Pedido` **Por autorizar, Autorizada o En proceso** creado en los últimos 90 días (fijo). Borrador y Cancelado no cuentan. `drill_down` trae hasta 20 activos y 20 inactivos (por nombre) con la misma definición que los conteos; `*_truncado` indica que hay más.
- `clientes_nuevos` (EC-817): clientes no dados de baja (`activo`) del mismo alcance que `clientes_activos` con `created_at` dentro del mes calendario en curso, en hora del centro de México. No exige compras ni usa la regla de actividad de `clientes_activos` (#1862). `desde` y `hasta` son el primer y el último día del mes, ambos incluidos (como `fecha_desde`/`fecha_hasta` en el resto del API). Los clientes anteriores al historial no tienen `created_at` y no cuentan en ningún mes. Sin empresa llega `"disponible": false` como los demás bloques.
- `cartera_antiguedad`: `CuentaPorCobrar` `Pendiente`/`Parcial` con `fecha_vencimiento` ya pasada, de facturas activas y no canceladas. Las CxC vivas **sin `fecha_vencimiento`** van aparte en `sin_vencimiento` (no cuentan como vencidas). `drill_down`: hasta 20, la más antigua primero.

### Proveedores: escritura (`/api/v1/terceros/proveedores/`)

- **Permisos (#1960)**: `POST` exige `C-COMPRAS-PROV` o `C-CONFIGURACION`; `PUT`/`PATCH`, `E-COMPRAS-PROV` o `E-CONFIGURACION`; `DELETE`, `D-COMPRAS-PROV` o `D-CONFIGURACION`. Sin ninguno, `403 {"detail": "No tienes permiso para esta acción (E-COMPRAS-PROV o E-CONFIGURACION)."}` antes de leer el body o de buscar al proveedor. Superusuario y administrador de empresa pasan siempre. Las lecturas no cambian.
- `empresa` es **solo lectura**: la asigna el servidor con la empresa del usuario. Si el body la manda, se ignora; un PATCH/PUT no la cambia.
- Usuario sin empresa → `400 {"empresa": ...}` en el POST.
- `contacto_principal`, `telefono` y `email` son opcionales: si no se conocen, se omiten o van como `""` (no `null`). Un `email` con formato inválido sigue siendo `400`.
- `moneda`: global o privada de la empresa del proveedor; de otra empresa → `400 {"moneda": ...}`.
- `DELETE` es baja lógica: `activo = false` y `fecha_baja` = fecha del día.
- **Clasificación** (booleanos opcionales, `false` por defecto; un proveedor puede tener varias): `es_proveedor_mp` (compras de materia prima), `es_proveedor_pt` (compras de producto terminado), `es_internacional` (compras internacionales), `es_bordador` (centro de bordado) y `es_maquilero` (centro de confección de producción). El listado filtra con `?es_proveedor_mp=true`, etc.; varios filtros se combinan con AND.
- **`?clasificacion=`** (EC-1172, solo en el listado): uno o varios de esos cinco campos, separados por coma y unidos con **OR**. `?clasificacion=es_maquilero,es_bordador` trae a los que son maquileros, bordadores o ambos, cada uno una vez; `?es_maquilero=true&es_bordador=true` sigue trayendo solo a los que son ambos. Se combina con AND con los `es_*`, `activo`, `search`, `ordering` y la paginación. Vacío no filtra; cualquier otro valor (también `true`/`false`, o uno inválido en la lista) → `400 {"clasificacion": ["Clasificación inexistente. Admite: …"]}`.
- **Internacional**: `es_internacional=true` exige al menos uno de `internacional_telas`, `internacional_avios`, `internacional_prendas` (si no, `400 {"es_internacional": ...}`) y `pais` (`400 {"pais": ...}`). Marcar uno de los tres sin `es_internacional` → `400 {"es_internacional": ...}`. `tax_id` es opcional.
- Un `es_bordador` puede ser `centro_confeccion` de una salida a maquila con origen **OB**; para OP y OR sigue siendo obligatorio `es_maquilero`. Rechazo → `400 {"centro_confeccion": ["…"]}` (EC-1172): en una OB, "El proveedor está dado de baja." o, si está activo, "El proveedor no es maquilero ni bordador."; en OP y OR, siempre "El proveedor no está activo como maquilero.".
- Solo lectura (POST/PATCH los ignoran): `saldo_anterior`, `saldo_actual`, `saldo_acumulado`, `plazo_real_dias`, `fecha_ultima_compra`, `fecha_ultimo_pago`, `fecha_baja`.

### Histórico de Órdenes de Compra por Proveedor (EC-399)

- **Endpoint**: `GET /api/v1/terceros/proveedores/{id}/historial-ordenes-compra/`
- Pensado para la ficha del proveedor (a diferencia del resumen de cliente, aquí sí es el listado completo y **paginado**, no solo los últimos 5).
- `get_object` acota por la empresa del usuario igual que el resto de `ProveedorViewSet` → 404 si el proveedor no es de tu empresa.
- Las OC también se acotan por la empresa del usuario (superusuario incluido), igual que `GET /api/v1/compras/ordenes/`.
- **Query params** (todos opcionales):
  | Param | Formato | Efecto |
  |---|---|---|
  | `estatus` | int (`OrdenCompra.EstatusOrdenCompra`) | Filtra por un solo estatus. Fuera de choices → `400` |
  | `fecha_inicio` | `YYYY-MM-DD` | `fecha_oc >=` |
  | `fecha_final` | `YYYY-MM-DD` | `fecha_oc <=` |
  | — | — | Fecha mal formada o imposible (`2026-02-30`) → `400`. `fecha_inicio > fecha_final` → `400` |
  | `page` / `page_size` | int | Paginación estándar DRF (`page_size` máx. 100, default 20) |
- **Respuesta**:
  ```json
  {
    "count": 34,
    "next": "http://.../historial-ordenes-compra/?page=2",
    "previous": null,
    "results": [
      { "id": 120, "folio": "OC-7-120", "estatus": 5, "estatus_label": "Recibida", "fecha_oc": "2026-09-10", "gran_total": "15400.00", "moneda_codigo": "MXN", "...": "resto de campos planos de OrdenCompraSerializer" }
    ],
    "resumen": {
      "total_ordenes": 34,
      "por_estatus": { "5": 28, "6": 2, "3": 4 },
      "monto_por_moneda": [ { "moneda": "MXN", "total": "410500.00" } ]
    }
  }
  ```
- `resumen` se calcula sobre el queryset ya filtrado (respeta `estatus`/`fecha_inicio`/`fecha_final` si se mandan), no solo sobre la página actual.
- `monto_por_moneda` excluye `CANCELADA` (mismo criterio que `resumen_comercial` de cliente).
- Solo trae OC activas (`activo=true`); una OC dada de baja no aparece aquí.
- `por_estatus` usa como llave el estatus **entero** (en JSON, string: `"3"`), igual que `results[].estatus`.
- `monto_por_moneda[].total` es string decimal, igual que los montos de `results`.
- Sin permiso de contabilidad (`puede_ver_contabilidad`): `results[]` omite los campos de montos y `resumen` no trae `monto_por_moneda`. Mismo filtro en `GET /api/v1/compras/ordenes/`.
- `GET /api/v1/compras/ordenes/`: sin ese permiso, `?ordering=` por un importe (`gran_total`, `subtotal`, `total`, `a_cuenta`, `flete`…) se ignora y queda el orden por defecto (#837). `?search=` busca en folio, referencia y nombre/razón social del proveedor; en `recepciones/` en folio, folio de OC/OP/SM, proveedor, remisión, factura y folio de cualquier pedido ligado (EC-1017); en `terceros/proveedores/` en código, nombre, razón social y RFC (#839).
- **Almacén destino y dirección de entrega** (OC): la OC guarda `almacen` (id, `null` si no se eligió) y devuelve `almacen_nombre`, `sucursal_direccion` (una línea: calle, colonia, ciudad, estado, C.P., país; `null` si la sucursal no la tiene capturada) y `sucursal_telefono`, en el listado, el detalle y la respuesta de `onboarding`/`PUT`. Se escribe con `orden_compra.almacen` en `POST ordenes/onboarding/` y en `PUT` (`null` lo quita). Debe ser un almacén activo de la empresa y de la sucursal de la OC; si no, `400 {"almacen"}`. `GET ordenes/onboarding/` trae `catalogos.almacenes[]` (`id_almacen`, `codigo`, `nombre`, `sucursal_id`) y cada `catalogos.sucursales[]` suma `direccion` (una línea), `direccion_linea1`, `direccion_linea2`, `ciudad`, `estado`, `cp`, `pais` y `telefono`. `GET recepciones/onboarding/` trae `almacen_id` en cada `busqueda.ordenes_compra[]` para preseleccionar el almacén al recibir (sigue siendo editable).
- **Varias facturas del proveedor en una recepción.**
  - **Alta:** `POST recepciones/onboarding/` acepta `recepcion.facturas_referencia: ["F-001", "F-002"]`, hasta 50 caracteres por folio.
    - Se recortan espacios. Un folio vacío o repetido (sin distinguir mayúsculas) da `400 {"recepcion": {"facturas_referencia": [...]}}`.
    - Si no viene `factura_referencia`, guarda el primer folio, que sigue siendo el que aparece en la búsqueda y el orden del listado.
    - `factura_referencia` sola funciona igual que antes.
  - **CxP:** solo se guardan los folios. No se crean facturas; esas se siguen capturando en finanzas.
  - **Respuesta:** el listado, el detalle y la respuesta del alta traen `facturas_referencia` en el orden capturado.
    - Las recepciones de antes, sin folios guardados, regresan `[factura_referencia]`; si no tienen ninguno, `[]`.
    - Va en la misma consulta, sin viajes extra.
- **Progreso de recepción** en `GET /api/v1/compras/ordenes/` y en el detalle `ordenes/{id}/`: `piezas_recibidas` (recibido en recepciones activas no canceladas menos lo que Calidad rechaza y la cuarentena ya devuelta al proveedor, sin contar la que sigue en cuarentena; misma regla que el pendiente de `recepciones/onboarding/`), `piezas_pendientes` (`total_piezas` − `piezas_recibidas`, mínimo 0) y `progreso_pct` (0–100, un decimal, contra `total_piezas`). Las piezas son strings con 4 decimales. En las demás respuestas que usan la forma de la OC (onboarding, cancelar) salen `null`. Se calcula en la misma consulta del listado, sin consultas extra. En el detalle, cada `recepciones[].detalles[]` trae `producto_variante_sku` y `producto_variante_talla` (nombre de la talla; `null` sin variante o sin talla), sin consultas extra (EC-879).
- **Paginación, orden y filtros de servidor** en `GET /api/v1/compras/ordenes/`, `compras/recepciones/` y `terceros/proveedores/` (#863):
  - `?limit=&offset=` → `{count, next, previous, results}`; `limit` se topa en 500. Sin `?limit=` (o con `?limit=` vacío) sigue llegando la lista completa.
  - `?limit=` que no es entero positivo (`abc`, `0`, `-1`, `1.5`) → `400 {"limit": ["Debe ser un entero positivo."]}`; `?offset=` negativo o no entero → `400 {"offset": ["..."]}` (#950). Antes se ignoraban y llegaba la lista completa sin paginar, como arreglo. Aplica a todo listado con `PaginacionOpcionalLimitOffset` y a `notificaciones/`.
  - `?ordering=` acepta solo una lista blanca (campo inválido → orden por defecto). OC: `id`, `folio`, `referencia`, `tipo_compra`, `tipo`, `fecha_oc`, `fecha_entrega_estimada`, `fecha_autorizacion`, `fecha_vencimiento`, `estatus`, `proveedor__nombre`, `sucursal__nombre`, `moneda__codigo_iso`, `pedido__folio`, `total_piezas`, los importes (solo con contabilidad), `created_at`, `updated_at`. Recepciones: `id`, `folio`, `tipo_origen`, `fecha_recepcion`, `estatus`, `remision`, `factura_referencia`, `proveedor__nombre`, `almacen__nombre`, `orden_compra__folio`, `orden_compra__tipo_compra`, `created_at`, `updated_at`. Proveedores: `id`, `codigo`, `nombre`, `razon_social`, `rfc`, `tipo`, `ciudad`, `estado`, `contacto_principal`, `email`, `telefono`, `fecha_alta`, `fecha_baja`, `fecha_ultima_compra`, `plazo_dias`, `dias_credito`, `activo`, `created_at`, `updated_at`.
  - Con `?ordering=` siempre se agrega `id` como último desempate (`-id` si el primer campo es descendente).
  - OC y recepciones: `?estatus=` (uno o varios separados por coma: `3` o `3,4`, EC-782; un valor no entero → `400 {"estatus": ["Debe ser un entero válido."]}`, uno inexistente → `400 {"estatus": ["Estatus inexistente."]}`), `?proveedor=`, `?sucursal=` (ids), `?fecha_desde=`/`?fecha_hasta=` (`YYYY-MM-DD`, sobre `fecha_oc` o el día de `fecha_recepcion`), `?tipo_compra=MP|PT` (en recepciones, el de la OC de origen). Solo recepciones: `?almacen=` y `?orden_compra=` (ids; uno de otra empresa no trae filas). Inválidos → `400` (#889).
  - OC y recepciones: `?con_proveedor=true|false` (EC-782; en recepciones desde EC-1017): con o sin `proveedor` (el FK es `SET_NULL`). El selector de OC de facturas de proveedor usa `?con_proveedor=true&estatus=1,2,3,4,5&search=...&limit=...` en vez de bajar la lista completa. El listado ya solo trae OC activas (`activo=true`).
  - Proveedores: `?activo=true|false` (default `true`; `false` lista las bajas). Una baja se abre en solo lectura: `GET {id}/`, `historial-ordenes-compra/` y `kpis-detalle/` responden `200`; `PUT`/`PATCH`/`DELETE` sobre ella → `400 {"detail": "El proveedor está dado de baja."}` (#888).
  - **OpenAPI (#973):** Swagger/ReDoc ya publican estos filtros: `ordenes/` (`tipo_compra`, `estatus`, `proveedor`, `sucursal`, `fecha_desde`, `fecha_hasta`, `moneda`, `con_proveedor`) y `recepciones/` (los mismos sin `moneda`, más `almacen`, `orden_compra`, `pedido`, `con_pedido` y `con_rechazos`; EC-1017; y `tipo_origen`, #1536). `ordenes/kpis/` y `recepciones/kpis/` se declaran como objeto libre (antes `ordenes/kpis/` decía `OrdenCompra`).
- **Mismo modo servidor en ventas y clientes (EC-757)**: `GET /api/v1/terceros/clientes/`, `ventas/cotizaciones/` (y `ventas/mesa-control/`), `ventas/pedidos/` y `ventas/oportunidades/`.
  - `?limit=&offset=` igual que arriba (tope 500; en oportunidades antes no había tope). Sin `?limit=` sigue la lista completa.
  - `?ordering=` con lista blanca y `id` de desempate; sin él, el orden por defecto: clientes por `nombre` (antes indefinido), cotizaciones y pedidos más reciente primero. Los importes (`gran_total`, `subtotal`…) **no** se aceptan (#537): se ignoran y queda el orden por defecto. Excepción: pedidos los acepta para quien ve importes (EC-782).
    - Clientes: `id`, `clave`, `nombre`, `razon_social`, `rfc`, `correo`, `telefono`, `ciudad`, `estado`, `giro_empresarial`, `dias_credito`, `created_at` (fecha de alta, EC-817), `fecha_ultima_compra` (EC-853, ver abajo), `telefono_mostrado` (#1770: el teléfono que muestra Mesa de Control, `telefono` o, si está vacío, `celular`; sin ninguno, NULL). Los NULL van al final en ambas direcciones: los clientes con `created_at` o `clave` NULL quedan al fondo también con `-created_at`/`-clave`. Solo los NULL: una cadena vacía (`clave: ""`) es un valor y se ordena como tal (con `clave` va al principio, con `-clave` antes de los NULL); por eso hoy los clientes "sin clave" pueden quedar repartidos entre ambos extremos (normalización `""`→NULL en EC-831). `fecha_alta` y `updated_at` no son campos de `Cliente`: estaban en la lista y respondían `500`; desde EC-826 se ignoran como cualquier campo fuera de la lista y queda el orden por defecto. `fecha_ultima_compra` volvió en EC-853, ahora como anotación real: el listado y el detalle de `GET /clientes/` traen `fecha_ultima_compra` (fecha ISO local o `null`; qué cuenta como compra: ver "Clientes en Mesa de Control") y `?ordering=fecha_ultima_compra`/`-fecha_ultima_compra` deja los clientes sin compras (`null`) al final en ambas direcciones. Ordena por el **momento** de la compra (`created_at` del pedido), no por la fecha que se muestra: dentro del mismo día, `-fecha_ultima_compra` pone primero la compra más reciente, e `id` solo desempata momentos idénticos. Alta y edición (`POST`/`PATCH`/`PUT`) no traen el campo, igual que `finanzas/clientes-contabilidad/`.
    - Cotizaciones: `id`, `estatus`, `tipo_pedido`, `oc`, `created_at`, `updated_at`, `autorizada_at`, `cliente__nombre`, `cliente__razon_social`.
      - `importe_sin_iva` (EC-811, también en `mesa-control/`) agrupa por el código de moneda recortado, el mismo de `?moneda=`, `opciones/` y `?ordering=moneda_codigo` (collation `C`: `"USD"` antes que `"aaa"`), y dentro de cada moneda ordena por el importe. En descendente se invierten los códigos y el importe. Sin moneda (nula, vacía o en blanco) va **al final en los dos sentidos**, como los vacíos de `piezas`, `vendedor_nombre` y `moneda_codigo` (EC-1081). Antes de #1817 iba primero en descendente (imitaba el orden en memoria del front, que ordena en el servidor desde EC-1073) y un código con espacios (`"US "`, `"   "`) formaba su propio grupo.
    - Pedidos: `id`, `folio`, `estatus`, `clasificacion`, `oc`, `created_at`, `updated_at`, `fecha_confirmacion`, `cliente_nombre`, `cliente_razon_social`, `cliente_rfc` y, desde EC-782, `piezas`, `piezas_programadas`, `piezas_surtidas`, `vendedor_nombre`, `subtotal`, `gran_total`.
  - Búsqueda: clientes `?search=` (nombre, razón social, RFC, clave, correo y, desde EC-853, `telefono` tal cual se guardó: sin normalizar espacios ni guiones; desde EC-1048 también `celular`, igual de literal; desde #1761 `contacto`; `telefono_2` no); pedidos `?q=` ahora busca en folio, OC, nombre, razón social y RFC del cliente (`?folio=` sigue solo por folio); cotizaciones `?q=` sin cambios (OC, cliente, id).
  - Todo se combina con `?search=`.
  - **KPIs de Mesa de Control — `GET /api/v1/ventas/mesa-control/kpis/` (EC-1061)**: mismo payload que `cotizaciones/kpis/` (`generado_en`, `total`, `por_estatus[]` con los 5 estatus y su `por_moneda[]`, `por_moneda[]`; `gran_total` en texto con dos decimales, por código de moneda, `null` al final). Alcance: el del listado de Mesa de Control, toda la empresa activa para el operador de mesa (no el sub-alcance por vendedor de `cotizaciones/kpis/`). Cuenta **todos** los estatus, no solo el `[2, 5]` del listado `mesa-control/`. Acepta los mismos filtros que el listado (`q`, `estatus`, `cliente`, `vendedor`, `fecha_desde`, `fecha_hasta`); cualquier otro parámetro (`ordering`, `limit`…) → `400`. Sin `?estatus=` trae los totales de cada estatus. Mismo permiso que el listado; quien no es de mesa de control, o no tiene empresa activa, recibe todo en cero (`200`), aun con filtros inválidos.

### Direcciones Cliente

Listado de direcciones registradas de los clientes, incluyendo información de ubicación y configuración.

- **Permisos de escritura (#1907):** el alta (`POST terceros/direcciones-clientes/`) y la edición (`PUT`/`PATCH terceros/direcciones-clientes/{id}/`) exigen `E-CRM-CLIENTES`, y la baja (`DELETE terceros/direcciones-clientes/{id}/`, lógica), `D-CRM-CLIENTES`, como las escrituras de clientes (#1896). El alta pide `E-` y no `C-`: en el front agregar una dirección es una edición del registro del cliente, y "Agregar Dirección" se muestra con `E-CRM-CLIENTES`. Sin el código: `403 {"detail": "No tienes permiso para esta acción (E-CRM-CLIENTES)."}` (o `(D-CRM-CLIENTES)`), antes de leer el body o de buscar la dirección (también para un id de otra empresa o inexistente, o un alta con un cliente de otra empresa). Superusuario y admin de empresa pasan. Las lecturas siguen sin código.

### Obtener Listado

- **Endpoint**: `GET terceros/direcciones-clientes/`
- **Alcance**: direcciones activas de la empresa del usuario (no solo de sus clientes asignados); el superusuario ve todas.
- **Filtros** (EC-775):
  - `?cliente=<id>`: solo las direcciones de ese cliente. Se aplica después del alcance por empresa: un cliente de otra empresa o inexistente regresa `200 []`. Un valor no entero es `400` para cualquier usuario, también sin empresa (`{"cliente": ["Debe ser un entero válido."]}`, lista como todo error de campo, #1627). Sin el parámetro (o vacío), la lista completa de la empresa.
  - Solo el listado: el detalle `{id}/` lo ignora.
- **Una sola predeterminada por cliente (#1956)**: guardar una dirección con `is_default: true` le quita la marca a la anterior en la misma operación; las demás no hay que editarlas. Dar de baja una dirección le quita la marca. La base también lo impide (`uq_direccion_default_por_cliente`).
- **Orden**: la predeterminada primero (`is_default=true`) y luego `id` ascendente. `?ordering=` lo reemplaza.
- **Paginación**: no; arreglo plano.
- **Respuesta**:
  ```json
  [
    {
      "id": 1,
      "is_default": true,
      "activo": true,
      "cliente": 1,
      "empresa": 73
    }
  ]
  ```

### Obtener registro individual por ID.

- **Endpoint**: `GET terceros/direcciones-clientes/{id}/`
- **Respuesta**:
  ```json
  {
    "id": 1,
    "is_default": true,
    "activo": true,
    "cliente": 1,
    "empresa": 73
  }
  ```

### Guardar direccion cliente.

- **Endpoint**: `POST terceros/direcciones-clientes/`
- **Body**:
  ```json
  {
    "cliente": 1,
    "empresa": 62,
    "is_default": true
  }
  ```

### Actualizar registro.

- **Endpoint**: `PATCH terceros/direcciones-clientes/{id}/`
- **Body**:
  ```json
  {
    "cliente": 1,
    "empresa": 62,
    "is_default": true
  }
  ```

---

## 🧾 Ventas - Cotizaciones (Onboarding)

**Base URL**: `/api/v1/ventas/`

El vendedor realiza el onboarding desde **Cotizaciones**. Al guardar la cotización:

- se crea/actualiza un registro en **Cotizaciones** con `estatus=Por Autorizar (2)`
- el detalle (productos/tallas/servicios por talla) se guarda en:
  - `CotizacionDetalle`: 1 registro por **producto**
    - `precio_lista`: snapshot del `Producto.precio_base` (referencia) al momento de cotizar
    - `precio_unitario`: precio editable (el vendedor puede ajustarlo y mesa de control valida)
  - `CotizacionDetalleTalla`: sub-líneas por **talla**:
    - `cantidad`
    - `lleva_bordado` + `bordado_config`
    - `lleva_serigrafia` + `serigrafia_config`
- los **servicios extras (ilimitados)** se guardan en:
  - `CotizacionServicioExtra`: (`nombre`, `monto`, `visible_en_factura`)
- **no** se crea `Pedido` ni se asigna folio `P-xxxxxx` hasta que **mesa de control autorice**

### 0) Dashboard: listar y ver cotizaciones

- **Listar (tabla)**: `GET /api/v1/ventas/cotizaciones/`
- **Scope**:
  - Vendedor (usuario normal): solo sus cotizaciones (`vendedor = request.user`)
  - Mesa de control (`is_admin_empresa`) / `is_superuser`: todas las cotizaciones de la empresa
- **Permisos de lectura (#1020, #1811)**: el listado, `kpis/`, `opciones/` y `tablero/` piden uno de `R-CRM`, `R-CRM-COTIZACIONES`, `R-MESACONTROL` o `R-MESACONTROL-COTI` (`CODIGOS_COTIZACIONES`); el detalle `{id}/` acepta además los de `/orders/[id]`. Sin el código: `403 {"detail": "No tienes permiso para consultar esta información."}`. Superusuario y admin de empresa pasan; el código no cambia el alcance. `opciones/` y `tablero/` iban sin código hasta #1811; `onboarding/` (GET) y `{id}/comentarios/` siguen sin código `R-*`.
- **Query Params (opcionales)**:
  - `q`: busca por `oc`, `cliente.nombre`, `cliente.razon_social`, `cliente.rfc` o `id` (si son dígitos ASCII, con o sin `#` delante y con o sin ceros a la izquierda: `1850`, `#1850`, `# 1850`, `01850`; #1864). Otra cosa (`²`, `12a`, miles de dígitos) sólo busca como texto, nunca `500`.
  - `estatus`: uno o varios separados por coma (ej: `2` o `2,5`)
- **Orden**: por defecto, más reciente primero (`created_at` descendente, desempate por `id` descendente). `?ordering=` acepta la lista blanca de cotizaciones, con `id` como desempate; un campo fuera de ella (p. ej. un importe) se ignora y queda el orden por defecto (EC-757, ver "Mismo modo servidor en ventas y clientes").
- **Campos útiles para tabla**:
  - `estatus_label`, `cliente_nombre`, `cliente_razon_social`, `pedido_id`, `pedido_folio`
  - `piezas`: sumatoria de `cantidad` en tallas (detalle de la cotización)
  - `vendedor` (id) y `vendedor_nombre` (string | null): nombre del vendedor de la cotización, sin consulta extra.
  - `importe_sin_iva`: importe antes de IVA (calculado a partir de `gran_total` e `iva`)

- **Ver cotización completa (modal)**: `GET /api/v1/ventas/cotizaciones/{id}/`
  - Incluye campo `detalles` (productos + tallas + bordado_config), `estatus_label`, `piezas` e `importe_sin_iva`.

### 1) Obtener datos para el formulario (búsquedas y catálogos)

- **Endpoint**: `GET /api/v1/ventas/cotizaciones/onboarding/`. `/api/v1/ventas/mesa-control/onboarding/` ya no existe (#1722; era una copia heredada que nadie usaba): GET `404`, POST `405`. Mesa de Control usa esta misma ruta para capturar cotizaciones y `pedidos/{id}/editar-mesa-control/` para editar pedidos.
- **Alcance**: sólo la empresa activa del usuario, superusuario incluido; sin empresa, listas vacías. Un vendedor que no es admin de empresa sólo ve sus clientes.
- **Query Params (opcionales)**:
  - `cliente_q`: busca clientes por razón social, nombre o RFC.
  - `cliente_id` (o `cliente`): llena `busqueda.direcciones_envio` con las direcciones activas de ese cliente.
  - `producto_q`: busca productos por subcadena (sin distinguir mayúsculas) en `nombre`, `descripcion`, `cod_proscai` o `codigo`. Ya no coincide por id ni por precio (EC-1044).
  - `producto_limit`: tope de productos, 1–1000; `all`, `0` o `-1` = todos; un valor no entero responde `400` con la clave del parámetro (#1732). **Sin `producto_limit` ni `limit` no hay tope**: regresa todos los productos, como siempre. Con más filas que el tope, `busqueda.productos_truncado` es `true`.
  - `limit`: alias de `producto_limit` (si vienen los dos, manda `producto_limit`). **No topa `clientes`**: siempre llegan completos (EC-1044).
  - `producto_ids`: ids separados por comas (máx. 500), p. ej. `producto_ids=12,40`, para resolver productos ya elegidos (editar una cotización) sin bajar el catálogo. Regresa esos productos de la empresa activa **activos o no y aun sin variantes activas** (`activo` lo indica; `variantes` puede venir vacía), sin aplicar `producto_q` ni el tope. Un id de otra empresa responde igual que uno inexistente (no viene). Un token inválido o más de 500 ids: `400 {"producto_ids": [...]}`.
  - `solo=productos`: respuesta ligera con sólo `busqueda.productos` y `busqueda.productos_truncado` (sin `vendedor`, `catalogos`, `clientes` ni `direcciones_envio`). Se combina con `producto_q`/`producto_limit` o con `producto_ids`. Otro valor se ignora.
  - `solo=contexto` (#1734): todo lo demás (`vendedor`, `catalogos`, `busqueda.clientes`, `busqueda.direcciones_envio`), con `busqueda.productos` vacío y `busqueda.productos_truncado` en `false`, sin consultar productos ni variantes. Los parámetros de productos (`producto_q`, `producto_limit`, `limit`, `producto_ids`) se ignoran: uno inválido ya no responde `400` (#1757).
- **Productos**: sin `producto_ids`, sólo activos con al menos una variante activa. Orden `nombre`, luego `id` (determinista para el tope). En `variantes`, sólo las activas; dentro de cada color, tallas en orden canónico.
- **Respuesta (resumen)**:
  ```json
  {
    "vendedor": { "id": 1, "username": "user", "email": "user@mail.com", "empresa_id": 1 },
    "catalogos": {
      "formas_pago": [{ "value": "01", "label": "01 - Efectivo" }],
      "metodos_pago": [{ "value": "PUE", "label": "PUE - Pago en una sola exhibición" }],
      "usos_cfdi": [{ "value": "G03", "label": "G03 - Gastos en general" }],
      "colores": [{ "id": 76, "nombre": "MARINO", "codigo": "MAR", "codigo_hex": "#000080" }],
      "tipos_pedido": [{ "value": 1, "label": "Stock" }, { "value": 2, "label": "Fabricacion" }],
      "regimenes_fiscales": [{ "value": "601", "label": "601 - General de Ley Personas Morales" }],
      "matriz_compatibilidad": { "...": "procesos/ubicaciones por línea (EC-575)" }
    },
    "busqueda": {
      "clientes": [{
        "id": 10,
        "razon_social": "Cliente SA",
        "nombre": "Cliente",
        "rfc": "XAXX010101000",
        "correo": "cliente@demo.com",
        "telefono": "8110000000",
        "direccion_fiscal": "Calle 1",
        "colonia": "Centro",
        "codigo_postal": "64000",
        "ciudad": "Monterrey",
        "estado": "NL",
        "giro_empresarial": "Textil",
        "sat_regimen_fiscal_id": 3,
        "sat_regimen_fiscal__codigo": "601",
        "sat_regimen_fiscal__descripcion": "General de Ley Personas Morales",
        "sat_uso_cfdi_id": 5,
        "sat_uso_cfdi__codigo": "G03",
        "sat_uso_cfdi__descripcion": "Gastos en general"
      }],
      "productos": [{
        "id": 50,
        "codigo": null,
        "cod_proscai": "B00066",
        "nombre": "BATA EJECUTIVA DAMA BLANCO",
        "descripcion": "",
        "precio_base": 439.0,
        "activo": true,
        "categoria_producto": 141,
        "variantes": [{
          "sku": "B00066BLACH",
          "color": { "id": 3, "nombre": "BLANCO", "codigo_hex": "#ffffff" },
          "talla": { "id": 1, "nombre": "CH" }
        }]
      }],
      "productos_truncado": false,
      "direcciones_envio": []
    }
  }
  ```
- **Con `solo=productos`**: `{"busqueda": {"productos": [...], "productos_truncado": false}}`.

### 2) Crear cotización (con detalle)

- **Endpoint**: `POST /api/v1/ventas/cotizaciones/onboarding/`

**Reglas del flujo**

- Los renglones idénticos (mismo producto o `producto_nombre_externo`, color, categoría, dirección, tallas y `precio_unitario`) se juntan en **1 `CotizacionDetalle`**; con `precio_unitario` distinto quedan separados (#1836).
- Las tallas repetidas de un renglón se consolidan sumando `cantidad`, salvo las que traen `precio_unitario` propio distinto: cada una conserva el suyo (#1836).
- **Precio por talla (#1836)**: `detalle[].tallas[].precio_unitario` es opcional, con las reglas del `precio_unitario` del renglón (hasta 10 dígitos y 2 decimales; `null` no se acepta, se omite). Cada talla guarda: (1) el suyo, si viene; (2) si no, al editar (`cotizacion_id`), el que ya tenía esa talla en el mismo renglón (mismo producto o `producto_nombre_externo` y color) mientras el `precio_unitario` del renglón no cambie; (3) si no, el del renglón. Así, guardar sin tocar precios conserva los de cada talla (p. ej. los de una recompra) y cambiar el precio del renglón se lo aplica a todas sus tallas, salvo a las que traen el suyo. `subtotal_talla`, `subtotal_linea`, `subtotal` y `gran_total` salen de esos precios. Valor inválido → `400` sin guardar nada, en la ruta del renglón y la talla: `{"detalle": {"0": {"tallas": {"1": {"precio_unitario": ["Se requiere un número válido."]}}}}}` (o `"Asegúrese de que no haya más de 10 dígitos en total."`, `"Asegúrese de que no haya más de 2 decimales."`, `"Este campo no puede ser nulo."`). La copia que hace la edición de Mesa de Control a la cotización lleva los precios por talla que quedaron en el pedido.
- Si una talla viene con `lleva_bordado=true`, entonces `bordado_config` es requerido y se guarda en `CotizacionDetalleTalla.bordado_config`.
- Si una talla viene con `lleva_serigrafia=true`, entonces `serigrafia_config` es requerido y se guarda en `CotizacionDetalleTalla.serigrafia_config`.
- `precio_unitario` es editable por el vendedor; `precio_lista` queda como referencia del precio base al momento de cotizar.
- `servicios_extras` es opcional y permite agregar cargos ilimitados con control de visibilidad en factura (`visible_en_factura`).
- **Totales**: los calcula el servidor al guardar (alta, edición por onboarding o `PATCH`, recompra y, desde #1832, la copia del pedido que hace `editar-mesa-control/`); los `subtotal`/`gran_total` que mande el cliente se ignoran. El pedido usa la misma cuenta (#1832, ver "Pedidos" › **Totales**). `subtotal` = Σ `subtotal_linea` (bruto) y `gran_total` = (`subtotal` − `descuento_global` + Σ servicios extra `monto × cantidad` + `flete` + `seguros` + `ieps` + `envio` + `programa_bordados` + `bordado_pantalones_extras` + `serigrafia` + `reflejante`) × (1 + `iva`/100), a centavos con medio centavo hacia arriba. Desde #1838 esos seis cargos del encabezado (IEPS incluido, que va antes del IVA) entran siempre a la base; antes, con alguno distinto de 0 se conservaba el `gran_total` del cliente. Como `flete` y `seguros`, no aceptan negativos: `400 {"envio": ["Debe ser mayor o igual a 0"]}` (en el onboarding, dentro de `cotizacion`). Un `anticipo` mayor a ese total → `400 {"anticipo": ["El anticipo no puede ser mayor al total"]}` (en el onboarding, dentro de `cotizacion`).
- **Importes en la respuesta (#1837)**: el alta y la edición (`onboarding/`, `POST /cotizaciones/`, `PATCH /cotizaciones/{id}/`) y las acciones que regresan la cotización (`enviar-revision`, `autorizar`, `rechazar`, `aceptar-cambios`, `rechazar-cambios`, `recomprar`, `editar-mesa-control`) traen `importe_sin_iva` (número) junto a `importe_iva` (texto con dos decimales), como el listado y el detalle: suman `gran_total` (con `iva` 0, `importe_iva` es `"0.00"`). Salen de `gran_total` e `iva` ya guardados, sin consultas extra. `aprobado_snapshot.cotizacion` también los guarda (como texto); `rechazar-cambios` sólo restaura campos del modelo.
- La cotización queda en `estatus=Por Autorizar (2)` para que mesa de control valide.
- **Código postal de envío (`codigo_postal`, EC-570, #1816)**: 5 dígitos, con la regla de clientes: si el cliente (el del body o, si no viene, el que la cotización ya tiene) es extranjero (`XEXX010101000`) se acepta el CP de su país; sin cliente, la regla general. Aplica en el alta y la edición por onboarding, en `POST /cotizaciones/`, en `POST /mesa-control/` y en `PATCH /cotizaciones/{id}/`, solo si `codigo_postal` viene en el body: un `PATCH` sin él no falla por el valor guardado. Inválido → `400 {"codigo_postal": ["El código postal debe tener exactamente 5 dígitos."]}` (en el onboarding, dentro de `cotizacion`). Desde #1816 `""` (o solo espacios) se guarda como `null`, también en el pedido (`PATCH /pedidos/{id}/` y `pedidos/{id}/editar-mesa-control/`, que copia el `codigo_postal` del pedido a la cotización), así que esa copia tampoco deja `""`. Lo ya guardado no se limpia.

**Línea de muestra (sin SKU de catálogo)**: en vez de `producto`, se manda `producto_nombre_externo` (texto libre, obligatorio para este caso). Dos campos opcionales que el vendedor puede sugerir en esta misma línea:
- `color`/`color_id` → `CotizacionDetalle.color`.
- `categoria_producto`/`categoria_producto_id` → `CotizacionDetalle.categoria_producto` (nuevo). Ninguno de los dos se valida como obligatorio ni exclusivo aquí — es orientación para cuando producción/catálogo den de alta el producto real (ver "Pedidos con Producción Especial" más abajo).
- **Tallas por categoría**: con `categoria_producto`, las tallas deben ser de esa categoría (p. ej. Chamarra → CH…6XG, no 1/3/5); si no → `400 {"detalle": "La talla 1 no corresponde a la categoría Chamarra."}`. Una categoría sin tallas configuradas no acepta ninguna → `400 {"detalle": "Partida N: la categoría X no tiene tallas configuradas."}`, la misma regla que el catálogo (#927); sin categoría no se valida. Front: llenar el selector con `GET /api/v1/catalogo/talla/?categoria_producto=<id>` al elegir la categoría.

**Folio de Pedido**

- El folio `P-xxxxxx` se asigna **solo** cuando mesa de control autoriza (`POST /api/v1/ventas/cotizaciones/{id}/autorizar/`).

**Body (ejemplo)**

```json
{
  "cotizacion": {
    "sucursal": 1,
    "cliente": 10,
    "moneda": 1,
    "persona_pagos": "Juan Pérez",
    "correo_facturas": "facturas@cliente.com",
    "telefono_pagos": "8110000000",
    "forma_pago": "01",
    "metodo_pago": "PUE",
    "uso_cfdi": "G03",
    "embarque_parcial": false,
    "envio": "0.00",
    "flete": "0.00",
    "seguros": "0.00",
    "observaciones": "Notas opcionales"
  },
  "detalle": [
    {
      "producto": 50,
      "precio_unitario": "250.00",
      "tallas": [
        {
          "talla": 1,
          "cantidad": 6,
          "lleva_bordado": true,
          "bordado_config": {
            "ubicaciones": [
              { "codigo": "F", "ancho_cm": 0, "alto_cm": 0, "color_hilo": null }
            ],
            "notas": "Opcional"
          }
        },
        {
          "talla": 2,
          "cantidad": 4,
          "lleva_bordado": false,
          "lleva_serigrafia": true,
          "serigrafia_config": {
            "ubicacion": "PECHO",
            "tintas": 1,
            "notas": "Serigrafía 1 tinta"
          }
        }
      ]
    }
  ],
  "servicios_extras": [
    {
      "nombre": "Serigrafía (cargo global)",
      "monto": "1500.00",
      "visible_en_factura": false
    },
    { "nombre": "Envío express", "monto": "250.00", "visible_en_factura": true }
  ]
}
```

**Respuesta**

```json
{
  "cotizacion": { "id": 10 },
  "detalles": [
    {
      "id": 555,
      "cotizacion": 10,
      "producto": 50,
      "precio_lista": "300.00",
      "precio_unitario": "100.00",
      "tallas": [
        {
          "id": 901,
          "talla": 1,
          "cantidad": 6,
          "lleva_bordado": true,
          "bordado_config": { "ubicaciones": [] }
        }
      ]
    }
  ],
  "servicios_extras": [
    {
      "id": 1,
      "nombre": "Serigrafía (cargo global)",
      "monto": "1500.00",
      "visible_en_factura": false
    }
  ]
}
```

### 3) Edición con ventana de tiempo + notificación a mesa de control

- **Endpoint**: `PATCH /api/v1/ventas/cotizaciones/{id}/`
- Regla: la edición está permitida dentro del periodo configurado. Si la cotización ya estaba `Autorizada (3)`, al editar pasa a `Cambios Por Autorizar (5)` y mesa de control debe decidir.
- **En revisión (2) y Cambios por autorizar (5) no se editan (#1948)**, tampoco un administrador o el superusuario: `400 {"cotizacion_id": "..."}` en `onboarding/` y `400 {"cotizacion": "..."}` en `PATCH cotizaciones/{id}/` y en `POST`/`PATCH cotizacion-detalle/`. Desde 2, Mesa de Control la rechaza (4) y el vendedor la corrige; desde 5, Mesa acepta o rechaza los cambios.
- La edición **no** modifica el `Pedido` automáticamente en este flujo de vendedor. El `Pedido` solo se actualiza si mesa de control ejecuta `aceptar-cambios` o usa el endpoint directo de edición de pedido documentado más abajo.
- Para editar también el detalle (productos/tallas/bordado), re-envía `POST /api/v1/ventas/cotizaciones/onboarding/` agregando `cotizacion_id` (y el detalle completo actualizado).

---

## 📦 11. Pedidos

Gestión de pedidos generados a partir de cotizaciones autorizadas.

### Permisos de lectura (#1740)

Como cotizaciones y clientes (#1020), las lecturas de `/api/v1/ventas/pedidos/` piden el código de la ruta del frontend que las hace (`nucleo.permisos`). Antes bastaba la sesión: cualquier usuario con empresa leía los pedidos de toda su empresa, sus KPIs y la exportación.

| Lectura | Códigos (cualquiera) |
|---|---|
| Listado `GET pedidos/` | Los de las pantallas de pedidos (`R-CRM-PEDIDOS`, `R-MESACONTROL-PEDIDOS`, `R-WMS-PEDIDOS`, `R-COMPRAS-PEDIDOS`) y los de los selectores de pedido: OC (`R-COMPRAS-OC`), resurtido de pre-órdenes (`C-PRODUCCION-OP`), facturación y CxC (`R-CONTABILIDAD-FACTURACION`, `R-CONTABILIDAD-CXC`, `R-CONTABILIDAD`) y movimientos de inventario (`R-CONFIGURACION`) |
| Detalle `GET pedidos/{id}/`, `cotizacion/`, `trazabilidad/`, `documentos/`, `stock-detalle/` | Los de `/orders/[id]` (`CODIGOS_PEDIDO_NEUTRO`: las 4 pantallas de pedidos, `R-PRODUCCION-OB`, `R-PRODUCCION-OR`, `R-PRODUCCION-CM`, `R-PRODUCCION-OP`, `R-COMPRAS-OC`, `R-WMS-PICKING`, `R-WMS-PACKING`, `R-WMS-ENVIO`) |
| `kpis/`, `kpis-mesa/`, `opciones/`, `exportar/` | Los de las 4 pantallas de pedidos |

- Sin ninguno → `403 {"detail": "No tienes permiso para consultar esta información."}`. Superusuario y admin de empresa pasan siempre. Un `DENY` del código lo quita.
- El alcance no cambia: con el código se sigue viendo solo la empresa activa (otra empresa → `404`).
- Sin empresa activa no hay códigos (son por empresa) → `403`, salvo un permiso concedido sin empresa (#1038).
- `GET/PATCH programar/` y `GET editar-mesa-control-contexto/` conservan su regla de Mesa de Control (`400 {"permiso": ...}`); las escrituras, la suya.
- Para quien no es admin cuesta una consulta fija por petición (resolver sus códigos), no por fila.

### KPIs de Mis Pedidos (EC-420)

- **Endpoint**: `GET /api/v1/ventas/pedidos/kpis/`
- Siempre es "MIS pedidos" (igual que `?mis_pedidos=true`): filtra por `cotizacion.vendedor = usuario autenticado`. Sin query params.
- Solo **`pedidos_activos`** trae datos reales. `otif`, `lead_time_promedio` y `pedidos_en_riesgo` responden `"disponible": false` + `"motivo"` — el sistema no registra fecha/cantidad de entrega ni fecha compromiso del pedido. **Pinta esos 3 como "próximamente", no los ocultes ni los calcules en frontend.**
- Pide un código de las pantallas de pedidos (#1740, ver "Permisos de lectura"). Sin empresa asignada no hay códigos → `403`; con un permiso concedido sin empresa, 200 con los 4 bloques en `disponible: false` y `puede_ver_importes: false`.
- **Importes (EC-784)**: misma regla que el listado y el detalle de pedidos. Trae `"puede_ver_importes": true|false`; sin permiso se omiten `valor` de `por_moneda[]` y `gran_total` de `drill_down[]` (conteos, folios y estatus no cambian) y el drill-down son los 20 activos más recientes (`-id`), no los de mayor monto. Usa `puede_ver_importes` para decidir si pintar montos.

```json
{
  "generado_en": "2026-10-07T20:00:00Z",
  "pedidos_activos": {
    "disponible": true,
    "total": 12,
    "por_moneda": [{ "moneda": "MXN", "total": 12, "valor": "185000.00" }],
    "drill_down": [
      { "id": 88, "folio": "PED-000088", "estatus": 4, "estatus_label": "EN PROCESO", "gran_total": "10500.00", "moneda": "MXN", "cliente_nombre": "Comercializadora Ejemplo" }
    ],
    "drill_down_total": 12, "drill_down_truncado": false
  },
  "otif": { "disponible": false, "motivo": "..." },
  "lead_time_promedio": { "disponible": false, "motivo": "..." },
  "pedidos_en_riesgo": { "disponible": false, "motivo": "..." },
  "puede_ver_importes": true
}
```

- `valor` va **por moneda** (`por_moneda`): no se suman monedas. `drill_down` trae hasta 20 pedidos activos (`AUTORIZADA`+`EN PROCESO`), ordenados por `gran_total` desc (por `id` desc sin permiso de importes); `drill_down_truncado` avisa si hay más.

### Modo servidor de Mesa de Control y Compras › Pedidos (EC-782)

Lo que `/operations/orders`, `/procurement/orders` y `/sales/orders` calculaban en el navegador sobre la lista completa. Todo sale de `pedidos_visibles` (la empresa del usuario; superusuario, todas): un pedido de otra empresa nunca aparece en filas, conteos ni opciones. Los importes siguen la regla de lectura del pedido (`puede_ver_contabilidad`, EC-784): **a quien no los ve se le ignoran en silencio** los rangos de importe y el orden por importe — contar o reordenar filas por un monto oculto lo dejaría deducir.

#### Filtros de columna — `GET /api/v1/ventas/pedidos/`

Se suman a los que ya había (`q`, `search`, `folio`, `cliente`, `vendedor`, `sucursal`, `fecha_desde`/`fecha_hasta`, `estatus`, `mis_pedidos`, `sin_clasificar`, `programado`, `con_muestras`). Solo en el listado (y en `exportar/` y `kpis-mesa/`); el detalle no se filtra. Inválido → `400 {"<parámetro>": "..."}`.

| Parámetro | Valor | Filtra |
|---|---|---|
| `moneda` | id | `moneda` del pedido (el selector de CxC pendiente usa `cliente` + `moneda`). |
| `clasificacion` | `A`…`F`, `X`; uno o varios separados por coma | `clasificacion` (`?sin_clasificar=true` sigue para los vacíos). |
| `confirmado` | `true` / `false` | `fecha_confirmacion` puesta / vacía (EC-748). **No** es el booleano contable `por_confirmar`. |
| `mes` | `AAAA-MM` | mes de `created_at` en hora de México. |
| `mes_confirmacion` | `AAAA-MM` o `sin_confirmar` | mes de `fecha_confirmacion` en hora de México, o los que no la tienen. |
| `piezas_min` / `piezas_max` | entero, admite `-` (una fracción como `0.5`, `+5` o `1_0` → `400`) | `piezas` (todas las tallas, muestras incluidas). |
| `subtotal_min` / `subtotal_max` | número | `subtotal`. Ignorado sin permiso de importes. |
| `gran_total_min` / `gran_total_max` | número | `gran_total`. Ignorado sin permiso de importes. |
| `muestras` | `con` / `solo` / `sin` | `con`: alguna pieza de muestra; `solo`: todas las piezas son de muestra; `sin`: ninguna (sobre `piezas_muestra` y `piezas`, igual que la etiqueta del front). `?con_muestras=true` sigue igual (alguna **línea** de muestra). |

Los rangos son como `matchesRangeFilter` del front: **mínimo inclusivo, máximo exclusivo** (`1 a 50 piezas` = `piezas_min=1&piezas_max=51`; `Hasta 10,000` = `subtotal_max=10000`).

Los rangos de importe usan la precisión de la columna (`subtotal`/`gran_total`: 10 dígitos, 2 decimales): un valor con más dígitos o decimales (p. ej. `1e999999` o `1.234`) responde `400 {"gran_total_max": ["..."]}` (una lista con un mensaje, como los demás filtros; #1627), igual en `exportar/` y `kpis-mesa/`.

#### Orden por columnas — `?ordering=`

Además de la lista blanca de EC-757 (`id`, `folio`, `estatus`, `clasificacion`, `oc`, `created_at`, `updated_at`, `fecha_confirmacion`, `cliente_nombre`, `cliente_razon_social`, `cliente_rfc`), en el listado y en `exportar/`:

- `piezas`, `piezas_programadas` (Σ `programacion_conf.programaciones[].cantidad`, la misma suma que valida `editar-mesa-control`; 0 sin programación), `piezas_surtidas`, `vendedor_nombre` (vacíos al final en ambos sentidos).
- `subtotal`, `gran_total`: solo para quien ve importes; para el resto se ignoran y queda el orden por defecto (como OC, #837).
- `id` es siempre el último desempate (`-id` si el primer campo es descendente): las páginas con `offset` no repiten ni pierden filas. Son subconsultas por pedido, sin JOINs que multipliquen filas; el `count` no cambia.

#### Exportar — `GET /api/v1/ventas/pedidos/exportar/`

El conjunto filtrado **sin paginar** (para el CSV/PDF de Compras › Pedidos): mismos filtros, `search`, `ordering`, alcance y regla de importes que el listado; `limit`/`offset` no aplican. Una consulta.

**Tope (#971):** máximo **5000** pedidos. Si el filtro trae más, responde `400 {"detail": "La exportación excede 5000 pedidos. Acota los filtros (fechas, estatus, cliente).", "tope": 5000}` y no se exporta nada (nunca un archivo recortado). El front debe mostrar `detail`.

Respuesta `200`, arreglo de:

```json
[{ "id": 88, "folio": "P-00088-2026", "estatus": 3, "estatus_display": "AUTORIZADA", "oc": "OC-1",
   "cliente": 12, "cliente_razon_social": "Cliente SA", "cliente_nombre": "Cliente",
   "created_at": "2026-10-01T15:00:00Z", "fecha_confirmacion": null, "clasificacion": "B",
   "piezas": 120, "vendedor_nombre": "Ana López", "subtotal": 10000.0, "gran_total": 11600.0,
   "moneda": 1, "moneda_codigo": "MXN" }]
```

Sin permiso de importes no vienen `subtotal` ni `gran_total`.

#### KPIs de Mesa de Control — `GET /api/v1/ventas/pedidos/kpis-mesa/`

Las tarjetas de Mesa de Control **con los mismos filtros que el listado** (todos los de arriba, `search` incluido). Es una acción nueva: `kpis/` (EC-420, "mis pedidos") no cambia. Una consulta.

```json
{ "generado_en": "2026-11-06T12:00:00Z",
  "total": 116, "confirmados": 39, "por_confirmar": 77, "cancelados": 1,
  "por_moneda": [{ "moneda_id": 1, "moneda": "MXN", "total": 101, "valor": 8909627.16 },
                 { "moneda_id": 7, "moneda": "USD", "total": 15, "valor": 910942.2 }],
  "puede_ver_importes": true }
```

- **Los cancelados (estatus 5) no cuentan** en `total`, `confirmados`, `por_confirmar` ni `por_moneda`: `total` = `confirmados` + `por_confirmar`. Van aparte en `cancelados` (mismos filtros), así que `total` + `cancelados` = `count` del listado con los mismos parámetros. Con `?estatus=5` todo sale en 0 salvo `cancelados`.
- Un pedido cancelado con `POST /pedidos/{id}/cancelar/` queda además `activo=false`: no sale en el listado salvo con `?estatus=5` explícito, pero sí se lee en el detalle (`GET /pedidos/{id}/`, con `motivo_cancelacion`; #1118). Ninguna escritura lo encuentra (404). Aquí no cuenta; `cancelados` cuenta los que siguen activos con estatus 5 (p. ej. anteriores a esa regla).
- `confirmados` = con `fecha_confirmacion`. `valor` = Σ `gran_total` por moneda (nunca se suman monedas).
- Sin permiso de importes: `puede_ver_importes: false` y cada fila de `por_moneda` sin `valor` (los conteos quedan). Sin empresa: todo en 0.

#### Opciones de filtros — `GET /api/v1/ventas/pedidos/opciones/`

Valores de los filtros de encabezado, en el estilo de `existencias/por-almacen/resumen/` (EC-774): sobre **todos** los pedidos que el usuario ve, sin reaccionar a los filtros. Una consulta. Único parámetro: `mis_pedidos=true` (otro → `400`; `format` de DRF siempre se acepta, como en todos los endpoints que rechazan parámetros desconocidos).

```json
{ "cliente": [{ "value": 12, "label": "Cliente SA" }],
  "vendedor": [{ "value": 7, "label": "Ana López" }],
  "mes": [{ "value": "2026-10", "label": "Octubre 2026" }],
  "mes_confirmacion": [{ "value": "2026-10", "label": "Octubre 2026" }, { "value": "sin_confirmar", "label": "Sin confirmar" }],
  "clasificacion": [{ "value": "A", "label": "A - 2 a 5 días" }],
  "moneda": [{ "value": 1, "label": "MXN" }, { "value": 7, "label": "USD" }] }
```

- `moneda` (#1762): las monedas de los pedidos visibles; `value` es el id que va en `?moneda=` y `label` el código. Si dos comparten código (la global y una propia de la empresa), cada etiqueta lleva además el nombre: `MXN (Peso mexicano)`. En orden alfabético, en la misma consulta.
- `cliente`: uno por id; `value` va en `?cliente=`. Desde #1763 la etiqueta sale de la **foto del pedido más reciente** de ese cliente en el conjunto (la de las filas del listado): `cliente_razon_social` del pedido o, si está vacía, su `cliente_nombre`; si los dos están vacíos, la razón social del catálogo o, sin ella, su nombre. Antes era siempre el catálogo, que puede haber cambiado después del pedido. Es la misma etiqueta que `parcialidades/opciones/`. `vendedor`: el de la cotización de origen (nombre completo o correo), `value` va en `?vendedor=`. Ambos en orden alfabético.
- `mes` / `mes_confirmacion`: más reciente primero, en hora de México; `sin_confirmar` aparece solo si hay pedidos sin confirmar. `clasificacion`: solo las presentes.

#### Automatización de Órdenes de Trabajo (Producción)

> 🚨 **Decisión de negocio (Presidencia) — v2 en producción**
>
> Al autorizar una cotización el backend **NO genera automáticamente** órdenes de trabajo. La sección anterior (OP / OB / OR / OCM automáticas) quedó **deshabilitada** por decisión de Presidencia y el código está preservado comentado para uso futuro.
>
> El flujo actual es manual / onboarding por módulo:
>
> - La cotización autorizada se convierte en **`Pedido`** con folio `P-xxxxxx`.
> - Las órdenes de trabajo se crean **desde los endpoints onboarding de Producción**:
>   - `POST /api/v1/produccion/orden-bordado/onboarding/` para bordado
>   - Endpoints equivalentes para reflejante / corte de manga cuando estén disponibles.
> - Para surtido de almacén se usa el flujo tradicional `WMS → Picking` (documento-only, sin transferencias ni OT automáticas).

- **Listar**: `GET /api/v1/ventas/pedidos/`
  - **Importes**: sin permiso de contabilidad (`puede_ver_contabilidad`: contabilidad de ventas **o** de compras, EC-784; ver el detalle abajo), cada fila omite `gran_total` y `subtotal` (los campos de `CAMPOS_CONTABILIDAD_PEDIDO`), igual que el detalle. Paginado o no, la llave no viene; el frontend no debe suponerla (#947). Aplica a todas las variantes del listado (`mis_pedidos`, `programado`, `estatus`, programación de mesa de control).
  - **Filtros de columna, exportación, KPIs de Mesa de Control y opciones de filtros**: ver "Modo servidor de Mesa de Control y Compras › Pedidos (EC-782)" arriba.
  - **Orden**: por defecto, más reciente primero (`created_at` descendente, desempate por `id` descendente). `?ordering=` acepta la lista blanca de pedidos, con `id` como desempate; un campo fuera de ella se ignora y queda el orden por defecto (EC-757, ver "Mismo modo servidor en ventas y clientes"). Desde EC-782 incluye `piezas`, `piezas_programadas`, `piezas_surtidas`, `vendedor_nombre` y, solo para quien ve importes, `subtotal`/`gran_total`.
- **Detalle**: `GET /api/v1/ventas/pedidos/{id}/`
- **Totales (#1832)**: `subtotal` y `gran_total` los calcula el servidor con la regla de la cotización (ver "Crear cotización" › **Totales**): `subtotal` = Σ `subtotal_linea` (bruto) y `gran_total` = (`subtotal` − `descuento_global` + Σ servicios extra `monto × cantidad` + `flete` + `seguros` + `ieps` + `envio` + `programa_bordados` + `bordado_pantalones_extras` + `serigrafia` + `reflejante`) × (1 + `iva`/100), a centavos con medio centavo hacia arriba. Se recalculan en cada guardado: `POST`/`PATCH`/`PUT /pedidos/`, autorizar y aceptar cambios de la cotización, `editar-mesa-control/` y los renglones sueltos (`POST`/`PATCH` de `/pedido-detalle/` y `/pedido-detalle-talla/`, que además recalculan el importe del renglón, #1121). Los `subtotal`/`gran_total` que mande el cliente, o los de la cotización, se ignoran sin error: los buenos son los de la respuesta (antes se guardaban tal como llegaban). Reglas, contra los importes recalculados; un `400` no guarda nada:
  - `anticipo` mayor al `gran_total` → `400 {"anticipo": ["El anticipo no puede ser mayor al total"]}`. En `PATCH` sólo se revisa si el body trae `anticipo`, `descuento_global`, `flete`, `seguros`, `iva` o alguno de los seis cargos (EC-571: un `PATCH` sin montos no se rechaza por lo guardado). Los renglones sueltos no lo revisan.
  - `descuento_global` mayor al `subtotal` → `400 {"descuento_global": ["El descuento global no puede ser mayor al subtotal"]}`, en cualquier guardado; negativo → `400 {"descuento_global": ["Debe ser mayor o igual a 0"]}`.
  - `ieps`, `envio`, `programa_bordados`, `bordado_pantalones_extras`, `serigrafia` y `reflejante` no aceptan negativos, como `flete` y `seguros`: `400 {"envio": ["Debe ser mayor o igual a 0"]}`.
  - En `editar-mesa-control/` estos errores van dentro de `pedido` (`{"pedido": {"anticipo": ["El anticipo no puede ser mayor al total"]}}`); en los demás caminos, en la raíz.
  - Los pedidos existentes no se migran: se recalculan la próxima vez que se guardan por cualquiera de estos caminos, también con un `PATCH` sólo de `clasificacion` o `fecha_confirmacion`.
- **Cancelar**: `POST /api/v1/ventas/pedidos/{id}/cancelar/` con `{"motivo": "..."}`. Solo mesa de control / admin. En una transacción:
  - devuelve al inventario lo que el pedido descontó al autorizar (movimiento `ENTRADA` + auditoría);
  - libera sus reservas `ACTIVA`;
  - deja `estatus=5` y `activo=false` (el pedido deja de listarse) y guarda el motivo en la auditoría (`modulo=ventas`, `accion=CANCELAR`).

  `200`: `{"id", "folio", "estatus": 5, "activo": false, "motivo", "inventario_devuelto": [{"producto_id", "producto_variante_id", "cantidad"}], "reservas_liberadas"}`.

  Errores (`400`): `motivo` (falta), `permiso` (no es mesa de control), `pedido` (ya cancelado, o tiene picking, packing, factura, OP u orden de bordado/reflejante/corte de manga sin cancelar). `404` si ya no existe o es de otra empresa. No hay `DELETE` de pedidos ni cancelar por `PATCH estatus=5`.
  - Campos de contabilidad (dinero / forma*pago / metodos_pago / uso_cfdi / subtotal / iva / gran_total / precios_unitarios*$\_en_detalles_tallas_servicios):
    - ✅ Se envían **completos** si el usuario tiene contabilidad de ventas **o** de compras (EC-784): roles `Mesa-de-Control`, `Ventas`, `ContaVentas`, `MesaControlYVentas`, `Compras`, `Contabilidad` o `ContaCompras` (o es `is_superuser` / `is_admin_empresa`). Es la misma regla de **lectura** en listado, detalle, respuestas de alta/edición, `editar-mesa-control` y `kpis/`.
    - ✍️ **Escribirlos** (PATCH/PUT de importes, forma/método de pago o uso CFDI, #537) y `POST /pedidos/{id}/recomprar/` exigen contabilidad de **ventas** (`Mesa-de-Control`, `Ventas`, `ContaVentas`, `MesaControlYVentas`, o `is_superuser` / `is_admin_empresa`). `Compras`, `Contabilidad` y `ContaCompras` ven los montos pero reciben `403` al **cambiarlos** o recomprar; si los reenvían **sin cambio** (un formulario que devuelve lo que leyó) el PATCH pasa. La comparación es por valor ya interpretado (`"200.0"` = `"200.00"`, `""` = `null` en los choices). Quien no ve los importes recibe `403` con sólo mandarlos, aunque acierte el valor.
    - 🔒 **Con factura timbrada (#1886)**: si el pedido tiene una factura con CFDI vigente (timbrado o en vuelo, `cfdi_pendiente`, y no cancelado ante el SAT; la regla de `facturas_del_pedido`, una factura de otra empresa no cuenta), `metodo_pago` y `forma_pago` ya van en ese CFDI y no cambian: `PATCH`/`PUT /pedidos/{id}/` y `editar-mesa-control/` responden `400 {"metodo_pago": ["El método de pago ya va en el CFDI de la factura A-15 de este pedido: para cambiarlo, cancela antes ese CFDI."]}` (y lo mismo en `forma_pago`). Reenviar el valor guardado pasa; el admin los muestra de solo lectura. Para cambiarlos se cancela antes el CFDI.
    - ❌ Se **eliminan del JSON** (no vienen en el response) para `WMS` o cualquier otro rol.
  - **Nuevo (Picking v2 Tracker)**: `tracker_picking` — 5 KPIs de surtido del pedido, derivados de TODOS los `Picking` activos (sin importar `almacen_destino`, regla de negocio v2). Shape **exactamente igual** que `header.tracker` del onboarding de WMS Picking (SSoT):
    | Campo | Tipo | Fórmula | UI recomendada |
    |---|---|---|---|
    | `total_prendas_pedido` | `str` | `SUM(PedidoDetalleTalla.cantidad)` de todo el pedido | Card "Prendas del pedido" |
    | `total_asignado` | `str` | `SUM(PickingDetalle.cantidad_asignada)` en pickings activos no cancelados **sin filtro de almacén destino** | Card "Prendas con folio picking" |
    | `total_surtido` | `str` | `SUM(PickingDetalle.cantidad_surtida)` en pickings activos no cancelados (idem) | Card "Prendas surtidas" |
    | `pct_asignado_pedido` | `str` (0.0000 - 100.0000) | `(total_asignado / total_prendas_pedido) * 100` (4 decimales, 0 si 0 prendas) | Progress bar grande "Asignado a folio picking" |
    | `pct_surtido_pedido` | `str` (0.0000 - 100.0000) | `(total_surtido / total_prendas_pedido) * 100` (idem) | Progress bar grande "Surtido" |
    > Ejemplo pedido de 500 piezas con 2 pickings de 250 → `pct_asignado_pedido: "100.0000"`, `pct_surtido_pedido: "100.0000"` **independientemente de a qué almacenes fueran destinados cada picking**. Ambos se cuentan igual para el tracker.
    - Fórmulas y SSoT centralizado en [pendientes.py → `armar_tracker_pedido()`](file:///c:/Users/Jesús%Ibarra/Desktop/django-backend-v2/wms/services/picking_pipeline/pendientes.py#L163-L196) y [picking_service.py → `PickingService._armar_tracker`](file:///c:/Users/Jesús%Ibarra/Desktop/django-backend-v2/wms/services/picking_service.py#L61-L69). Onboarding WMS y detalle Pedido devuelven exactamente los mismos valores.
  - **Nuevo (Picking v2 Tracker)**: `folios_picking[]` — lista compacta de **todos los folios picking activos** del pedido (sin filtro de almacén destino) para trazabilidad de ubicación:

    ```ts
    type FolioPickingResumen = {
      id: number;
      folio: string; // PK-xxxxxx / folio legible
      estado: string | number; // estado actual del picking (Picking.Estado)
      created_at: string; // ISO timestamp
      almacen_origen: number | null;
      almacen_origen_nombre: string | null; // DÓNDE SE TOMARON LAS PRENDAS
      almacen_destino: number | null;
      almacen_destino_nombre: string | null; // DÓNDE SE MANDARON (APARTADOS, PROCESO, MP, PT, etc.) — el valor clave para trazabilidad de ubicación
      almacen_actual: number; // dónde están hoy las prendas (misma regla que el traslado)
      almacen_actual_nombre: string;
      operador: number | null;
      operador_nombre: string | null;
      total_lineas: number;
      total_lineas_completas: number;
      cantidad_asignada_total: string; // cuántas prendas de este pedido están en este folio (string Decimal)
      cantidad_surtida_total: string;
    };
    ```

    - Consumo Next.js: renderiza una tabla/grid "Historial de ubicación por picking" — cada renglón representa un folio; click en el folio abre `wms/pickings/${id}` en modal/pestaña nueva para ver el detalle completo de líneas y ubicación.

  - **Nuevo (Picking v2 Tracker)**: En cada renglón de `detalles[]` (PedidoDetalleReadSerializer) llega `detalles[].tracker_picking` (mismo shape 5 KPIs pero a nivel de la línea del pedido).
  - **Nuevo (Picking v2 Tracker)**: En cada talla anidada `detalles[].tallas[]` (PedidoDetalleTallaReadSerializer) llegan:
    | Campo | Tipo | Significado |
    |---|---|---|
    | `cantidad_asignada_picking` | `str` | Cuántas de esas prendas ya tienen folio picking (suma de todas las líneas activas, sin filtro de almacén). |
    | `cantidad_surtida_picking` | `str` | Cuántas ya están marcadas como surtidas en sus líneas de picking correspondientes. |
  - **Nuevo (SKU de producción de muestras)**: cada talla de `detalles[].tallas[]` trae `sku_produccion` (`string | null`, solo lectura): el `sku` de la `VarianteProductoProduccion` activa de esa línea + talla (la que genera `variante-onboarding` en producción) — es decir, el SKU que copiaría `POST /pedidos/{id}/vincular-sku-muestra/`.
    - `null` si la línea no es muestra (`producto_nombre_externo` `null` o `""`; un nombre de solo espacios **sí** cuenta como muestra, mismo criterio que `pedidos-especiales` en producción), si la talla aún no tiene variante activa, o si la variante no tiene `sku`.
    - Junto con `sku_muestra` (mismo objeto) da los estados sin llamar a producción:
      | `sku_produccion` | `sku_muestra` | Estado |
      |---|---|---|
      | `null` | `null` | Sin SKU de producción todavía (o la línea no es muestra). |
      | valor | `null` | Hay SKU listo para vincular. |
      | valor | mismo valor | Vinculado. |
      | valor | otro valor | `sku_muestra` quedó desfasado. |
      | `null` | valor | Vinculado, pero ya no hay SKU de producción visible para esa talla: la línea se convirtió a producto de catálogo, o se cambió la `talla` (o el propio `sku_muestra`) por el `PATCH` genérico de `/pedido-detalle-talla/`. |
    - Mismo criterio que usa `vincular-sku-muestra` para buscar la variante (activa, por línea + talla, con `sku`). Ambos exigen que la línea siga siendo muestra.
    - Viaja en todas las respuestas que devuelven el pedido completo (`GET`/`POST`/`PATCH`/`PUT` de `/pedidos/`, `pedido` de `editar-mesa-control` y de autorizar cotización). No está en el listado ni en `/pedido-detalle-talla/`.
    - Costo: **una** consulta por petición para todo el pedido, nunca por línea ni por talla. En `GET`, `editar-mesa-control` y autorizar va en el prefetch del pedido (corre aunque no haya muestras); en la respuesta de `PATCH`/`PUT` se suma una más, y solo si el pedido tiene alguna línea de muestra.
  - **Ya existente**: `documentos[]` — lista de todos los documentos ligados al pedido (1 solo query por relación, prefetch optimizado).
    - **Shape de cada entrada**:
      ```ts
      type PedidoDocumento = {
        id: number;
        tipo:
          | "cotizacion"
          | "orden_compra"
          | "factura"
          | "orden_produccion"
          | "orden_bordado"
          | "orden_reflejante"
          | "orden_corte_manga"
          | "picking"
          | "packing"
          | "envio"
          | "entrega"
          | "devolucion"
          | "movimiento_inventario";
        label: string; // nombre legible del tipo ("Cotización", "Picking (WMS)", ...)
        folio: string; // folio natural del documento; si no tiene, cae a `id`
        fecha: string | null; // ISO string (date o datetime) del campo fecha/creación; null si no hay
        estatus: string | number | null; // label legible si hay choices (ex. "Autorizada"), null si el modelo no tiene estatus
      };
      ```
    - **Tipos registrados hasta ahora** (editar en `ventas/services/pedido_documentos_service.py → DOCUMENTOS_CONFIG` si hace falta agregar/quitar alguno):
      - `cotizacion` → Cotización origen (0 o 1)
      - `orden_compra` → Ordenes de compra vinculadas (0..N)
      - `factura` → Facturas (0..N)
      - `orden_produccion` → OP (0..N)
      - `orden_bordado`, `orden_reflejante`, `orden_corte_manga` → OTs (0..N cada una)
      - `picking`, `packing` → WMS (0..N cada una)
      - `envio`, `entrega`, `devolucion` → Logística (0..N cada una)
      - `movimiento_inventario` → MovInv ligados (0..N)
    - **Ejemplo de response**:
      ```json
      "documentos": [
        { "id": 52,  "tipo": "cotizacion", "label": "Cotización",         "folio": "COT-2025-0042", "fecha": "2025-06-18T09:12:00",  "estatus": "Confirmada" },
        { "id": 301, "tipo": "orden_compra", "label": "Orden de Compra",   "folio": "OC-0871",       "fecha": "2025-06-19",           "estatus": "Autorizada" },
        { "id": 990, "tipo": "orden_produccion", "label": "Orden de Producción", "folio": "OP-771",   "fecha": "2025-06-21T10:00:00",  "estatus": "En produccion" },
        { "id": 556, "tipo": "picking", "label": "Picking (WMS)",          "folio": "PK-2025-0112",  "fecha": "2025-07-05T09:00:00",  "estatus": "Surtida" }
      ]
      ```
  - Consumo en Next.js:

    ```ts
    // El usuario ya tiene sesión activa (cookie de Django).
    type PedidoDocumento = {
      id: number;
      tipo:
        | "cotizacion"
        | "orden_compra"
        | "factura"
        | "orden_produccion"
        | "orden_bordado"
        | "orden_reflejante"
        | "orden_corte_manga"
        | "picking"
        | "packing"
        | "envio"
        | "entrega"
        | "devolucion"
        | "movimiento_inventario";
      label: string;
      folio: string;
      fecha: string | null;
      estatus: string | number | null;
    };

    type Pedido = {
      id: number;
      folio?: string;
      gran_total?: string | number;
      documentos: PedidoDocumento[];
      // ... resto de campos ya conocidos
      detalles?: any[];
      servicios_extras?: any[];
    };

    // Fetch
    async function fetchPedido(id: number | string): Promise<Pedido> {
      const res = await fetch(`/api/v1/ventas/pedidos/${id}/`);
      if (!res.ok) throw new Error("Error cargando pedido");
      return res.json();
    }

    // En la UI, leer siempre con optional chaining:
    const granTotal = pedido?.gran_total ?? 0; // no romper en WMS/Compras
    const servicioMonto = pedido?.servicios_extras?.[0]?.monto ?? 0;

    // Renderizar lista de documentos con botón "Ver" que abra modal (endpoint de detalle por tipo se agrega después)
    // pedido.documentos.map(d => <li key={`${d.tipo}-${d.id}`}>{d.label} · {d.folio}</li>)

    // Para abrir "Ver detalles" del pedido en pestaña nueva:
    //   window.open(`/pedidos/${pedido.id}`, "_blank");
    //   o <Link href={`/pedidos/${pedido.id}`} target="_blank">Ver detalles</Link>
    ```

    - No asumas que existen los keys $$; usa `pedido?.campo ?? fallback` para no romper en WMS/Compras.
    - Para abrir en pestaña nueva desde "Ver detalles": `window.open(\`/pedidos/\${id}\`, "\_blank")`(o`next/navigation`+`<Link target="_blank">`).

### Recompra de pedido

Botón "Recompra" en el detalle del pedido: crea una **Cotización nueva** (no un pedido nuevo) con el mismo cliente/productos/tallas/precios del pedido, para que el vendedor la ajuste (cantidades, tallas, servicios extra, etc.) antes de mandarla a revisión/autorización — es el flujo normal de cotización, solo que pre-llenada.

- **Endpoint**: `POST /api/v1/ventas/pedidos/{id}/recomprar/`
- No requiere body.
- Efecto:
  - Crea una `Cotizacion` en estatus `BORRADOR (1)`, con `recompra: true` y `vendedor` = el usuario que hizo la petición.
  - Copia la cabecera del pedido (cliente, sucursal, moneda, forma/método de pago, uso CFDI, condiciones de pago, datos de envío, cargos, descuento e IVA, etc.). `subtotal` y `gran_total` no se copian: salen de los renglones con la regla de totales de la cotización (ver "Crear cotización", #1838).
  - Clona cada renglón (`PedidoDetalle` + tallas, incluyendo `bordado_config`/`reflejante_config`/`corte_manga_config`) y cada servicio extra a sus equivalentes de Cotización.
  - **No modifica el pedido original** — es solo lectura sobre él.
- **Respuesta** (`201`): mismo shape que `POST /api/v1/ventas/cotizaciones/onboarding/`, para reusar la misma pantalla de edición de cotización:
  ```json
  {
    "cotizacion": { "id": 55, "estatus": 1, "recompra": true, "cliente": 12, "gran_total": "580.00", "...": "resto de campos de Cotizacion" },
    "detalles": [
      {
        "id": 1,
        "producto": 7,
        "precio_unitario": "100.00",
        "subtotal_linea": "500.00",
        "tallas": [
          { "id": 1, "talla": 3, "talla_nombre": "CH", "cantidad": 5, "subtotal_talla": "500.00" }
        ]
      }
    ],
    "servicios_extras": [
      { "id": 1, "nombre": "Flete", "monto": "80.00", "cantidad": 1, "visible_en_factura": true }
    ],
    "pedido_origen": 45
  }
  ```
- Uso recomendado en Next.js: al recibir la respuesta, navegar a la pantalla de edición de cotización con `cotizacion_id = cotizacion.id` (la misma pantalla que usa `POST /cotizaciones/onboarding/` con `cotizacion_id` para editar) — el vendedor ajusta lo que necesite y de ahí sigue el flujo normal (enviar a revisión → autorizar → se genera un `Pedido` nuevo).
- Alcance: mismo aislamiento multi-tenant que el resto de `PedidoViewSet` (`get_object()` ya está acotado por `pedidos_visibles`); no hay restricción adicional de rol — cualquier usuario que pueda ver el pedido puede recomprarlo.

### Cotización del pedido (Pedido 360°, EC-787 / EC-794)

La cotización que dio origen al pedido, para quien ve el pedido aunque no vea la cotización en `/cotizaciones/{id}/` (cuyo alcance es el de ventas: vendedor propio o admin) — mesa de control, WMS, compras, producción.

- **Endpoint**: `GET /api/v1/ventas/pedidos/{id}/cotizacion/`
- Solo lectura.
- **Alcance**: el del pedido (`pedidos_visibles`, por empresa; el superusuario ve todos). La cotización debe ser de la misma empresa que el pedido.
- **Respuesta** (`200`): la misma forma que `GET /cotizaciones/{id}/` (`detalles[]` con `tallas[]`, `servicios_extras[]`, `piezas`, `importe_sin_iva`/`importe_iva`…) **sin `aprobado_snapshot`**, para todos los perfiles. El snapshot copia los importes de la cotización autorizada fuera del alcance del filtro de contabilidad; quien lo necesite lo sigue leyendo en `/cotizaciones/{id}/` o `mesa-control/{id}/`.
- **Subtotales (#1121)**: `subtotal_talla = cantidad × precio_unitario` (el de la talla o, si es nulo, el del renglón) y `subtotal_linea = Σ subtotal_talla`. Los calcula el backend al guardar; no se aceptan del cliente.
- **Importes**: misma regla de lectura que el detalle del pedido (`puede_ver_contabilidad`, EC-784). Sin ella se **eliminan** del JSON (no vienen en `null`) los campos de `CAMPOS_CONTABILIDAD_PEDIDO` en la cabecera, `precio_lista`/`precio_unitario`/`costo_unitario`/`subtotal_linea` en `detalles[]`, `precio_unitario`/`subtotal_talla` en `detalles[].tallas[]` y `monto` en `servicios_extras[]`.
- **`404`**: pedido inexistente, dado de baja o de otra empresa; pedido sin cotización; cotización de otra empresa que el pedido. El frontend lo pinta como "sin cotización disponible", no como error.

### Revisar inventario (disponibilidad del pedido)

Botón "Revisar inventario" en el detalle del pedido: por cada producto/talla del pedido, compara cuánto se pidió contra cuánto hay en existencia. **Se movió aquí desde Cotizaciones/Mesa de Control** — ahí vivía como `GET /mesa-control/{id}/stock-detalle/`, pero una cotización nunca se rechaza por falta de stock, así que el dato no tenía a dónde ir. Ese endpoint **ya no existe** (`404`); en el pedido sí tiene uso real, para decidir si hace falta reponer existencia o solicitar producción especial (ver más abajo).

- **Endpoint**: `GET /api/v1/ventas/pedidos/{id}/stock-detalle/`
- Solo lectura, sin efectos secundarios — no reserva ni descuenta nada.
- **Respuesta** (`200`):
  ```json
  [
    {
      "producto": "Playera Polo",
      "color": "Rojo",
      "tallas": [
        { "talla": "CH", "cantidad_pedida": 20, "stock_actual": 8, "diferencia": -12 }
      ]
    }
  ]
  ```
  - `diferencia = stock_actual - cantidad_pedida`. Negativa = falta stock para cubrir el pedido.
  - El stock se resuelve por `producto_variante` cuando la talla tiene variante asignada; si no, por `producto` a secas, sumando existencias de todos los almacenes de la sucursal del pedido.
  - Una línea con `producto_nombre_externo` (muestra sin catálogo) sale como `"producto": "Muestra sin producto"` si tampoco tiene `producto`.
- Alcance: mismo que el resto de `PedidoViewSet` — cualquier usuario con acceso al pedido puede consultarlo, sin gate adicional de mesa de control (es solo informativo).

### Solicitar producción (líneas sin SKU / muestras)

**No es un botón que dispare nada en el backend** — es un indicador automático. Cuando una línea del pedido (o de la cotización que le dio origen) se captura con `producto_nombre_externo` (texto libre, sin escoger un producto real del catálogo — típicamente una muestra), el backend marca esa talla con `requiere_produccion=True` **solo**; no hay checkbox que lo pueda forzar manualmente — cualquier valor que mande el frontend para ese campo se ignora y se recalcula siempre como `bool(producto_nombre_externo)` (`ventas/utils/helpers.py`).

- **Canal hacia producción**: `GET /api/v1/produccion/pedidos-especiales/` (`PedidoEspecialViewSet`, solo lectura) — lista los pedidos con al menos una línea `requiere_produccion=True` **y que ya tienen `clasificacion` y `fecha_confirmacion`** (filtro fijo, ver detalle en la sección de Pedidos Especiales más abajo). El detalle trae solo esas líneas/tallas especiales. El listado incluye pedidos dados de baja: cada fila trae `activo`, y `atrasado` (alerta de 24 h sin pre-orden ni OP) es siempre `false` cuando `activo=false` o el pedido está CANCELADO (EC-873). La alerta de 24 h debe leerse de `atrasado`, no armarse con `sin_avance` + `horas_en_produccion`: esos dos se siguen calculando igual para pedidos inactivos o cancelados (un inactivo sin pre-orden ni OP sigue con `sin_avance=true`). El detalle también trae `activo`.
- **No se genera ninguna Orden de Producción automáticamente**: `OrdenProduccion` exige un `ListaMaterialBom` activo por `producto_variante`, y una muestra sin SKU no tiene variante ni BOM — intentarlo fallaría por diseño. El flujo real es manual: producción da de alta el SKU/variante (proceso aparte, catálogo) y **después** crea la OP a mano desde `POST /api/v1/produccion/orden-produccion/`, mandando `pedido: <id>` en el body para ligarla al documento maestro (folio P) — `OrdenProduccion.pedido` ya es un campo normal, no hace falta nada nuevo para esto.

### Trazabilidad del pedido (tracker + semáforo)

En qué paso va el pedido, cuánto lleva y si va a tiempo. Todo se calcula en el servidor con lo que ya registran producción, WMS y finanzas; no hay nada que capturar.

- **Endpoint**: `GET /api/v1/ventas/pedidos/{id}/trazabilidad/`
- Solo lectura. Mismo alcance que el resto de `PedidoViewSet` (`404` para un pedido de otra empresa).
- **Respuesta** (`200`):
  ```json
  {
    "pedido": {
      "id": 120, "folio": "P-00120", "cliente": "Cliente SA",
      "estatus_label": "AUTORIZADA", "clasificacion": "D",
      "fecha_compromiso": "2026-11-03", "dias_restantes": 27, "total_piezas": 420
    },
    "resumen": {
      "paso_actual": "maquila",
      "avance": 34.5,
      "semaforo": "amarillo",
      "motivos": ["OB-2026-00045 detenida"],
      "facturado_pct": 0.0,
      "cobrado_pct": null
    },
    "pasos": [
      { "clave": "confirmado", "label": "Confirmado", "estado": "completo", "pct": 100.0, "hecho": null, "total": null },
      { "clave": "programado", "label": "Programado", "estado": "completo", "pct": 100.0, "hecho": 420, "total": 420 },
      { "clave": "surtido", "label": "Surtido", "estado": "completo", "pct": 100.0, "hecho": 420, "total": 420 },
      {
        "clave": "maquila", "label": "Maquila", "estado": "detenido", "pct": 38.1, "hecho": null, "total": null,
        "procesos": [
          {
            "clave": "bordado", "label": "Bordado", "estado": "detenido", "pct": 38.1,
            "hecho": 160, "total": 420, "sin_orden": 0,
            "ordenes": [
              { "tipo": "BORDADO", "id": 45, "folio": "OB-2026-00045", "estatus_label": "Detenido",
                "pct": 38.1, "hecho": 160, "cubierto": 420, "detenida": true }
            ]
          },
          { "clave": "reflejante", "label": "Reflejante", "estado": "no_aplica", "pct": null, "hecho": null, "total": null, "sin_orden": 0, "ordenes": [] },
          { "clave": "corte_manga", "label": "Corte de manga", "estado": "no_aplica", "pct": null, "hecho": null, "total": null, "sin_orden": 0, "ordenes": [] },
          { "clave": "op", "label": "Orden de producción", "estado": "no_aplica", "pct": null, "hecho": null, "total": null, "sin_orden": 0, "ordenes": [] }
        ]
      },
      { "clave": "empacado", "label": "Empacado", "estado": "pendiente", "pct": 0.0, "hecho": 0, "total": 420 },
      { "clave": "embarcado", "label": "Embarcado", "estado": "pendiente", "pct": 0.0, "hecho": 0, "total": 420 }
    ]
  }
  ```
- **Forma fija**: `pasos` siempre trae los 6 pasos en ese orden; cada paso trae siempre `clave/label/estado/pct/hecho/total`. `maquila.procesos` siempre trae los 4 procesos. Lo que no aplica viene con `estado: "no_aplica"` y `pct: null`.
- **`estado`**: `no_aplica` · `pendiente` · `en_proceso` · `completo` · `detenido`.
- **`resumen.semaforo`**: `verde` · `amarillo` · `rojo` · `terminado` (embarcado al 100%) · `gris` (cancelado, sin clasificación o clasificación `X`). `motivos` explica el color en texto listo para mostrar.
- **`resumen.paso_actual`**: el último paso que ya arrancó (`clave` de `pasos`).
- **`resumen.avance`**: promedio de Surtido, Maquila, Empacado y Embarcado (los que apliquen).
- **`resumen.cobrado_pct`**: `null` si el usuario no puede ver contabilidad o si el pedido no tiene cuentas por cobrar.
- **Cómo se mide cada paso** (todo en piezas contra `total_piezas`):
  - Confirmado: pedido autorizado + `clasificacion` + `fecha_confirmacion` (falta alguna → `en_proceso`, `pct: 50`).
  - Programado: suma de `programacion_conf.programaciones[].cantidad`.
  - Surtido: piezas con folio de picking (no cancelado).
  - Maquila: promedio de sus procesos. Bordado/reflejante: piezas avanzadas (avances capturados; una orden finalizada cuenta completa). Corte de manga: solo órdenes completadas (no tiene avances). OP: hitos de ruta crítica (4 hitos: kit completo, trazo, corte y corte recibido, + completada; el paquete técnico dejó de ser hito en EC-1130). `sin_orden` = piezas que llevan el proceso y aún no tienen orden de trabajo.
  - Empacado: piezas empacadas. Embarcado: piezas empacadas que ya tienen despacho.
  - `facturado_pct`: piezas en facturas emitidas.
- **Semáforo** (plazo = `fecha_confirmacion` → `fecha_compromiso`): rojo si ya venció o el avance va 30+ puntos atrás del plazo consumido; amarillo si va 10+ puntos atrás, hay una orden detenida, o quedan piezas sin orden de trabajo con más del 25% del plazo consumido; si no, verde.
- **Uso en Next.js**: una sola llamada. Tracker = `pasos.map(...)` (color por `estado`), semáforo = `resumen.semaforo` + `resumen.motivos`, y al expandir Maquila, `procesos[].ordenes[]` (cada orden se abre en su detalle por `tipo` + `id`).
- **Facturado y cobrado** solo cuentan las facturas de la empresa del pedido: una factura de otra empresa que apunta al pedido (dato legado, #1203) se ignora.

### Documentos del pedido (vista 360)

Cada documento que nació del pedido, para la pestaña "Documentos" del detalle. Endpoint aparte de `trazabilidad/` para no hacerla más lenta: pedirlo al abrir la pestaña.

- **Endpoint**: `GET /api/v1/ventas/pedidos/{id}/documentos/`
- Solo lectura. Mismo alcance que `trazabilidad/` (`404` para un pedido de otra empresa). Cada bloque, además, solo trae documentos de la empresa del pedido (EC-916).
- **Cada sección con las reglas de su módulo** (#1243): el mismo permiso de lectura y el mismo alcance por sucursal que el endpoint propio de esos documentos. Sin el permiso, la sección es `null` (ocultarla); con él, para quien no es admin ni superusuario, solo las filas de sus sucursales (`sucursales_permitidas()`). Admin y superusuario lo ven todo en la empresa activa.

  | Sección | Permiso (si no, `null`) | Por sucursal |
  |---|---|---|
  | `salidas_maquila` | `R-PRODUCCION-OP` (como `GET /produccion/salidas-maquila/`) | sucursal de la SM (EC-871) |
  | `facturas` | `R-CONTABILIDAD` o `R-CONTABILIDAD-FACTURACION`, o un departamento que ve importes del pedido (`puede_ver_contabilidad`, #1310) | sucursal de la factura (#753) |
  | `cobros` | `R-CONTABILIDAD` o `R-CONTABILIDAD-CXC`, o un departamento que ve importes del pedido (#1310) | un cobro con alguna línea de una factura de otra sucursal no sale (#1078) |
  | `movimientos_inventario` | — | sucursal del movimiento |
  | `pickings`, `despachos` | — | sucursal del picking; un despacho solo si su packing es visible (ni su `packing_id` ni su `packing_folio` salen si no) |
  | `ordenes_produccion` | `R-PRODUCCION-OP` (#1311) | sucursal de la OP, también en `documentos[]` del detalle |
  | `cotizaciones` | los del detalle de cotización (`CODIGOS_COTIZACIONES` + `CODIGOS_PEDIDO_NEUTRO`, #1311) | no; sin admin, solo las de las que es vendedor |
  | `ordenes_bordado`, `ordenes_reflejante`, `ordenes_corte_manga`, `packings` | — | regla #536 de `pedido.documentos` (EC-920) |
  | `pre_ordenes`, `envios`, `ordenes_compra` | — | no (son de la empresa; el módulo de OC no exige permiso) |

  Una sola resolución de permisos por petición (`permisos_efectivos`); las claves de departamento solo se consultan si los códigos no abren facturas y cobros (#1259, #1310).
- Número fijo de consultas, sin importar cuántos documentos tenga el pedido.
- **`pre_ordenes[]` de un pedido omitido (#1437)**: si la pre-orden tiene OP y el pedido no quedó ligado a ella (no es su pedido principal ni está en `OrdenProduccionPedido`: `crear-op` omite los pedidos del resurtido cancelados, dados de baja o de otra sucursal), la fila sigue saliendo pero con `op_id`, `op_folio`, `op_estatus` y `op_estatus_display` en `null`, `omitido: true` y `motivo_omision` (`"cancelado"`, `"dado de baja"`, `"de otra sucursal"`, lo que guardó `crear-op`; `null` si se convirtió antes de EC-980). En las demás filas `omitido` es `false` y `motivo_omision` `null`. Sin consultas extra.
- **Respuesta** (`200`), siempre con las 15 llaves; una lista vacía es "sin registros":
  ```json
  {
    "pre_ordenes": [{ "id": 3, "origen": "pedido", "estatus": "pendiente_validar", "op_id": null, "created_at": "...", "op_folio": null,
                     "op_estatus": null, "op_estatus_display": null, "omitido": false, "motivo_omision": null }],
    "salidas_maquila": [{ "id": 7, "folio": "SM-00007", "estatus": "ENVIADA", "fecha_envio": "2026-11-10", "fecha_recepcion": null,
                          "total_piezas": "120.00", "total": null, "centro_confeccion_nombre": "Maquila SA",
                          "op_folio": null, "ob_folio": "OB-00045", "or_folio": null }],
    "pickings": [{ "id": 93, "folio": "PICK-000029", "estado": "Completado", "almacen_actual": "APARTADOS" }],
    "movimientos_inventario": [{ "id": 501, "tipo_movimiento": "TRANSFERENCIA", "fecha_movimiento": "...", "observaciones": "...",
                                 "transferencia_folio": "TR-00014", "origen": "PT", "destino": "APARTADOS" }],
    "despachos": [{ "id": 12, "guia": "GUIA-1", "envio_id": null, "packing_id": 12, "estado": "ACTIVO", "motivo_cancelacion": "", "fecha_entrega": null, "packing_folio": "PACK-00012" }],
    "envios": [{ "id": 4, "transportista_id": 2 }],
    "facturas": [{ "id": 34, "folio": "FAC-00028", "estatus": "Emitida", "fecha_emision": "2026-11-12", "total": "1160.00", "moneda_codigo": "MXN" }],
    "cobros": [{ "cobro_id": 9, "importe_aplicado": "500.00", "folio": "COB-00009", "estatus": "Aplicado", "fecha": "2026-11-15",
                 "factura_folio": "FAC-00028", "moneda_codigo": "MXN" }],
    "cotizaciones": [{ "id": 51, "folio": null, "estatus": 3, "estatus_label": "AUTORIZADA", "fecha": "2026-11-01T17:02:11Z" }],
    "ordenes_compra": [{ "id": 235, "folio": "O-00002", "estatus": 3, "estatus_label": "Autorizada", "fecha": "2026-11-05", "saldo_cerrado": false }],
    "ordenes_produccion": [{ "id": 8, "folio": "OP-00008", "estatus": 1, "estatus_label": "Pendiente", "fecha": "..." }],
    "ordenes_bordado": [{ "id": 45, "folio": "OB-00045", "estatus": 2, "estatus_label": "Programado", "fecha": "..." }],
    "ordenes_reflejante": [],
    "ordenes_corte_manga": [],
    "packings": [{ "id": 12, "folio": "PACK-00012", "estatus": "COMPLETADO", "estatus_label": "Completado", "fecha": "..." }]
  }
  ```
- **`cotizaciones`, `ordenes_compra`, `ordenes_produccion`, `ordenes_bordado`, `ordenes_reflejante`, `ordenes_corte_manga`, `packings`** (EC-920): los mismos documentos que `documentos[]` del detalle del pedido (`GET /pedidos/{id}/`), con la misma relación y el mismo alcance (`documentos_visibles` en `ventas/services/pedido_documentos_service.py`): activos, de la empresa del pedido y, para quien no es admin ni superusuario, las OB/OR/OCM y packings solo de sus sucursales (#536). La OC cuenta en todos los pedidos que surte (#1263): los de `OrdenCompra.pedidos` (M2M) y el de la FK `pedido` (su primero); también en `documentos[]` del detalle. La OP, la principal o ligada por `pedidos_ids`. `folio` es `null` en la cotización (el modelo no tiene folio; se identifica por `id`). `estatus` es el valor guardado (entero o texto según el documento) y `estatus_label` su etiqueta; `fecha` es `created_at` (cotización y packing), `fecha_oc` (OC, solo fecha) o `fecha_inicio` (órdenes de producción). Sin importes: la pestaña no los necesita.
- **`ordenes_compra[].saldo_cerrado`** (#1954, solo lectura): `true` si la OC se dio por terminada sin recibir todo. Llega con `estatus: 5` y `estatus_label: "Recibida"`, igual que una recibida completa: usar este campo para distinguirla. Solo en las OC.
- **`facturas` / `cobros`**: `null` sin el permiso de su sección (tabla de arriba): ocultar esas secciones. Facturas activas; cobros activos y no cancelados aplicados a ellas. `moneda_codigo` es el código ISO (en un cobro sin moneda, la de su cuenta bancaria).
- **`salidas_maquila[].total`**: `null` sin `R-PRODUCCION-COSTOS` (mismo permiso que `GET /produccion/salidas-maquila/`); la sección entera es `null` sin `R-PRODUCCION-OP`. Es el total del documento SM, que puede cubrir más de un pedido; no es la parte de este pedido.
- **`movimientos_inventario`**: los ligados al pedido (p. ej. la salida del despacho) y los de las transferencias (TR) de sus pickings, alta y cada traslado, por `Transferencia.picking` (EC-916). Una TR manual nunca aparece aunque su texto mencione un picking.
- **`envios`**: el modelo no guarda guía ni fecha, y `Transportista` no tiene nombre (solo `empresa`), así que solo va `transportista_id`; la guía está en `despachos[].guia`.

### Stock digital (Vendedores y Mesa de Control)

Por SKU: cuánto hay, cuánto está comprometido y cuánto viene en camino. **Solo informativo**: no aparta piezas, no mueve inventario y no cambia cómo se autoriza ni cómo se surte un pedido.

- **Listado**: `GET /api/v1/ventas/stock-digital/` — SKUs activos de producto terminado de la empresa activa, ordenados por producto, color y talla de chica a grande (EC-1080), paginado (`page`; `page_size` 50 por omisión, entero de 1 a 200: otro valor → `400`; `page` inválido o fuera de rango → `404 "Página inválida."`).
  - `agrupar=producto` (formato producto → color → tallas): la página es de **productos**, no de SKUs. `count` cuenta productos y `page_size` también (20 por omisión, entero de 1 a 50); cada página trae **todos** los SKUs de sus productos que pasan los filtros, con la misma fila y el mismo orden, así que un producto nunca queda partido entre dos páginas. Los filtros siguen siendo por SKU (con `talla`, `solo` o `q` de un SKU solo vienen los SKUs que pasan, y cuentan sus productos). Cada fila trae además `entradas` (ver la tabla), para armar un renglón por orden con sus piezas por talla. Otro valor → `400 {"agrupar": [...]}`.
  - Filtros: `q` (por palabras, en cualquier orden: cada palabra debe aparecer en el SKU, el nombre de la variante, el del producto o el del color, p. ej. "blusa marino" u "oxford blusa"; hasta 10 palabras distintas, más → `400 {"q": [...]}`), `producto`, `categoria`, `color`, `talla` (ids), `variantes=1,2,3` (hasta 200 ids distintos, aunque estén inactivos; p. ej. los renglones de una cotización; presente y vacío → ningún SKU, no el catálogo), `sucursal` (solo existencias, pedidos, OP y OC de esa sucursal; misma regla que `mis-sucursales`: activa y, si no eres superusuario ni admin de empresa, una de tus sucursales permitidas; si no → `400 {"sucursal": [...]}`, #1799), `solo=disponibles|faltantes|comprometidos|entradas|existencia`. Un valor inválido → `400`.
- **Detalle**: `GET /api/v1/ventas/stock-digital/{variante_id}/` — los mismos totales y de dónde salen. Acepta `sucursal`. De otra empresa o inexistente → `404`.
- **Permisos**: `R-CRM`, `R-CRM-COTIZACIONES`, `R-CRM-PEDIDOS`, `R-MESACONTROL`, `R-MESACONTROL-COTI` o `R-MESACONTROL-PEDIDOS` (admin de empresa y superusuario pasan); sin ninguno → `403`.
- **Cálculo** (por SKU):

  | Campo | Regla |
  |---|---|
  | `existencia_real` | Existencia en `ALM-00`, de donde sale todo pedido. Lo que el picking ya pasó a apartados o embarque ya no cuenta. |
  | `comprometido` | Pedidos activos Autorizados (3) o En proceso (4): por talla, `pedida − surtida por picking` (nunca negativo). Se libera al surtir o al cancelar el pedido. |
  | `en_produccion` | OP activas abiertas (Pendiente, Preparación, En producción, Revisión, Detenido): `max(cantidad − recibido, en calidad)`; de una OP Completada, solo lo que sigue en Calidad. Recibido = lo que ya entró al inventario: recepciones activas no canceladas **ya liberadas por Calidad**, **menos lo que Calidad rechazó** en ellas (sin inspecciones anuladas), como en compras (#1424). En calidad = recepciones en Borrador o En calidad, más lo que Calidad dejó en cuarentena y no se ha devuelto al proveedor (EC-1155): llegaron pero aún no tienen existencia, así que siguen contando aquí (#1649). |
  | `en_compra` | OC activas Autorizadas o Parcialmente recibidas: `max(cantidad − recibido, en calidad)`; de una OC Recibida, solo lo que sigue en Calidad (misma regla que en OP). |
  | `en_transito_interno` | **Informativo**: lo recibido fuera de `ALM-00` que todavía no pasa al almacén de surtido (EC-983; regla de #1648 y #1650). Por almacén activo distinto de `ALM-00`: `min(existencia, recibido ahí)`, donde recibido = recepciones de OC u OP activas, no canceladas y ya liberadas por Calidad, menos lo que Calidad rechazó. Un almacén de tipo Tránsito cuenta completo. Lo que el picking pasó a apartados, bordado, reflejante o corte de manga ya es de su pedido y no cuenta. No entra en `existencia_real`, `disponible_hoy` ni `disponible_digital`. |
  | `disponible_hoy` | `existencia_real − comprometido`. |
  | `disponible_digital` | `existencia_real + en_produccion + en_compra − comprometido`. Negativa = faltante. |
  | `proxima_entrada` | La `fecha_entrega_estimada` más cercana de esas OP/OC (`null` si no se capturó). |
  | `proxima_entrada_folio`, `proxima_entrada_tipo` | De qué OP u OC es esa entrada: su folio y `produccion` o `compra`. La más cercana con fecha; sin fecha, al final. El mismo día, producción antes que compra y luego por folio. Si ninguna tiene fecha, `proxima_entrada` es `null` pero el folio y el tipo sí vienen; sin entradas, los tres son `null`. Igual en el listado y en el detalle. |
  | `entradas` | **Solo con `agrupar=producto`**. Las OP y OC que traen piezas de ese SKU: `[{"tipo": "produccion" \| "compra", "id", "folio", "fecha_entrega_estimada", "pendiente"}]` (`id` de la OP o de la OC). Una orden con dos renglones del mismo SKU es una sola entrada. `pendiente` es lo que falta por entrar de esa orden, con la regla de `en_produccion`/`en_compra`, así que las entradas suman `en_produccion + en_compra`. Van en el orden de la próxima entrada (la primera es `proxima_entrada`). Sin entradas, `[]`. No suma consultas. Ejemplo: `[{"tipo": "produccion", "id": 812, "folio": "OP-0123", "fecha_entrega_estimada": "2026-12-15", "pendiente": 50.0}]`. |

- **Respuesta del listado** (`200`):
  ```json
  {
    "count": 1, "next": null, "previous": null,
    "results": [
      {
        "variante_id": 10, "sku": "PLAY-ROJ-CH", "nombre": "Playera Polo Roja",
        "producto_id": 4, "producto_nombre": "Playera Polo", "categoria_id": 2, "categoria_nombre": "Playera",
        "color_id": 1, "color": "Rojo", "talla_id": 3, "talla": "CH", "activo": true,
        "existencia_real": 120.0, "comprometido": 30.0, "en_produccion": 50.0, "en_compra": 0.0,
        "en_transito_interno": 8.0, "disponible_hoy": 90.0, "disponible_digital": 140.0,
        "proxima_entrada": "2026-12-15", "proxima_entrada_folio": "OP-0123", "proxima_entrada_tipo": "produccion"
      }
    ]
  }
  ```
- **Detalle** (`200`): la misma fila, más:
  - `existencias[]`: `almacen_id`, `almacen`, `sucursal_id`, `sucursal`, `cantidad`.
  - `transito_interno[]`: lo que suma `en_transito_interno`, por almacén (solo los que tienen algo en tránsito), con la misma forma que `existencias[]`.
  - `compromisos[]` (primero el que se entrega antes): `pedido_id`, `folio`, `cliente_nombre`, `vendedor`, `sucursal_id`, `estatus`, `estatus_display`, `clasificacion`, `retenido`, `fecha_confirmacion`, `entrega_desde`, `entrega_hasta`, `pedida`, `surtida`, `pendiente`.
  - `entradas_produccion[]`: `op_id`, `folio`, `sucursal_id`, `estatus`, `estatus_display`, `pedido_folio`, `fecha_entrega_estimada`, `cantidad`, `recibido`, `en_calidad`, `pendiente`.
  - `entradas_compra[]`: `orden_compra_id`, `folio`, `sucursal_id`, `proveedor`, `estatus`, `estatus_display`, `fecha_entrega_estimada`, `cantidad`, `recibido`, `en_calidad`, `pendiente`.
  - `estatus_display` en tipo oración y con acentos en las tres listas ("En proceso", "En producción", "Parcialmente recibida"); `estatus` es el código (#1426). `recibido` es lo ya liberado por Calidad, neto de rechazos; `en_calidad`, lo que llegó y Calidad aún no libera (por eso una OC Recibida u OP Completada puede aparecer).
- Fuera de alcance: muestras sin SKU de catálogo y tallas de pedido sin variante.

---

## 🧮 Mesa de Control

- Ver cotizaciones pendientes: filtra por `estatus=2 (Por Autorizar)` y `estatus=5 (Cambios Por Autorizar)`.
- Autorizar cotización:
  - **Endpoint**: `POST /api/v1/ventas/cotizaciones/{id}/autorizar/`
  - **Reintento seguro (#1850)**: `Idempotency-Key` opcional; misma clave → `201` con la cotización y el pedido ya generado, también entre `/cotizaciones/` y `/mesa-control/` (ver «Compras - Reintentos seguros», acciones que no son altas).
  - Efecto: se **duplica** la cotización a `Pedido` con folio `P-xxxxxx`:
    - detalle (productos/tallas) + precios snapshot (`precio_lista` / `precio_unitario`)
    - servicios por talla (bordado/serigrafía + configs)
    - servicios extras ilimitados (`servicios_extras`)
    - encabezado: `subtotal` y `gran_total` del pedido salen de sus renglones con la regla de totales (#1832, ver "Pedidos" › **Totales**), no se copian de la cotización. Si el `anticipo` o el `descuento_global` no caben en esos importes → `400 {"anticipo": ["El anticipo no puede ser mayor al total"]}` o `400 {"descuento_global": ["El descuento global no puede ser mayor al subtotal"]}`, sin crear el pedido ni gastar folio; la cotización sigue en `Por Autorizar (2)`.
    - **no mueve inventario** (#704): las prendas se mueven con las transferencias (TR) de la orden de surtido (picking). `aceptar-cambios` tampoco.
    - cancelar un pedido viejo que sí tuvo `SALIDA` al autorizar la sigue devolviendo.
    - se marca la cotización como `Autorizada (3)` y se guarda un `aprobado_snapshot` del estado aprobado.
  - Regla crítica: **NO se generan órdenes de trabajo automáticamente** (OB/OR/OP/OCM). Las OT se crean de forma manual a través de los endpoints onboarding de Producción / WMS.
  - Defaults de facturación: si `cotizacion.persona_pagos / correo_facturas / telefono_pagos / forma_pago / metodo_pago / uso_cfdi` vienen `null`, el backend usa sensible defaults derivados del cliente (`razon_social`/`email`/`telefono`) y los TextChoices de `Cotizacion.FormaPago.TRANSFERENCIA`, `MetodoPago.PUE`, `UsoCfdi.G03`. Esto garantiza que la conversión `Cotizacion → Pedido` nunca falle por campos `NOT NULL` de facturación.
- Rechazar cotización:
  - **Endpoint**: `POST /api/v1/ventas/cotizaciones/{id}/rechazar/`
  - Body (obligatorio): `{"comentario": "Falta RFC"}`. Vacío, `null`, ausente o solo espacios → `400 {"comentario": "Indica el motivo del rechazo para que el vendedor lo vea."}`.
  - Efecto: la cotización pasa a `Rechazada (4)`, se guarda el motivo en `motivo_rechazo` y se agrega una fila `RECHAZO` al historial (`comentarios/`). **No** se crea pedido ni se gasta folio. Si ya está `Autorizada (3)` → `400 {"cotizacion": ...}`. Responde `{"cotizacion": {...}}`.
- Reenviar a revisión (vendedor):
  - **Endpoint**: `POST /api/v1/ventas/cotizaciones/{id}/enviar-revision/`
  - Body (opcional): `{"comentario": "Listo"}`. Solo se registra, como `REENVIO` en el historial, cuando la cotización estaba `Rechazada (4)` y el comentario no viene vacío.
  - Efecto: la cotización pasa a `Por Autorizar (2)`. Solo desde estatus 1, 4 o 5.
- Historial de comentarios:
  - **Endpoint**: `GET /api/v1/ventas/cotizaciones/{id}/comentarios/` (lista sin paginar, del más antiguo al más reciente).
  - `tipo`: `RECHAZO` (mesa de control) o `REENVIO` (vendedor).
  - Respuesta:

    ```json
    [
      {"id": 13, "tipo": "RECHAZO", "comentario": "Falta RFC", "autor": 1, "autor_nombre": "a1@x.t", "created_at": "2026-10-14T08:28:45.890187-06:00"},
      {"id": 14, "tipo": "REENVIO", "comentario": "Listo", "autor": 2, "autor_nombre": "v1@x.t", "created_at": "2026-10-14T08:28:45.894255-06:00"}
    ]
    ```

  - La cotización expone además `motivo_rechazo` (solo lectura): el último motivo de rechazo.
- Aceptar cambios:
  - **Endpoint**: `POST /api/v1/ventas/cotizaciones/{id}/aceptar-cambios/`
  - Efecto: se **aplican** los cambios de la cotización al `Pedido` ya existente (detalle + `servicios_extras`) y la cotización vuelve a `Autorizada (3)` con `aprobado_snapshot` actualizado. El encabezado del pedido (`subtotal`, `gran_total`) se recalcula de los renglones copiados (#1832), con los mismos `400` que autorizar y sin tocar nada si falla.
  - Si cambian cantidades:
    - el backend descuenta inventario adicional cuando el nuevo pedido aumenta cantidades
    - el backend regresa inventario cuando el nuevo pedido reduce cantidades
    - cada ajuste genera su `MovimientoInventario` (`SALIDA` o `ENTRADA`) y auditoría correspondiente
  - **Bloqueo (#420)**: los renglones del pedido se borran y recrean, así que si ya tienen algo ligado (factura, picking, órdenes de trabajo/producción, reservas, entregas…) responde `409 {"detail", "dependencias": [...]}` **sin tocar nada** (ni pedido ni inventario). Hay que cancelar/eliminar eso primero.
- Rechazar cambios:
  - **Endpoint**: `POST /api/v1/ventas/cotizaciones/{id}/rechazar-cambios/`
  - Efecto: se **revierte** la cotización al `aprobado_snapshot` (incluye detalle y `servicios_extras`) y vuelve a `Autorizada (3)`; el `Pedido` no se modifica.
- Editar pedido desde mesa de control:
  - **Precheck / contexto recomendado para frontend**: `GET /api/v1/ventas/pedidos/{id}/editar-mesa-control-contexto/`
  - Respuesta sugerida para Next.js:

    ```json
    {
      "pedido_id": 45,
      "folio": "P-000045",
      "editable": true,
      "modo": "estricto_contable_operativo",
      "requiere_ids_detalle": true,
      "permite_eliminar_renglones": false,
      "permite_eliminar_tallas": false,
      "permite_eliminar_servicios_extras": false,
      "requiere_cancelacion_previa": false,
      "codigo": null,
      "mensaje": "Pedido editable desde mesa de control.",
      "bloqueos": [],
      "tipos_bloqueo": []
    }
    ```

  - Uso recomendado en Next.js:
    - llamar primero el endpoint de contexto al abrir la pantalla
    - si `editable=true`, habilitar edición
    - si `editable=false`, mostrar la lista `bloqueos` sin intentar guardar
  - **Endpoint**: `POST /api/v1/ventas/pedidos/{id}/editar-mesa-control/`
  - Permiso: `is_superuser`, `is_admin_empresa` o usuario con rol activo de Mesa de Control.
  - Regla de autorización vigente:
    - backend resuelve Mesa de Control por `clave_departamento="MESACONTROL"`
    - también reconoce roles legacy como `codigo="MESACONTROL-0002"` o `nombre="Mesa-de-control"`
    - por lo tanto, un usuario de Mesa de Control **no necesita** ser `is_admin_empresa` para usar estos endpoints
  - Modo de operación: **estricto contable/operativo**.
  - Body: payload completo tipo documento. En edición segura, cada renglón existente del pedido debe enviarse con su `id` para actualizarlo sin romper referencias ligadas:

    ```json
    {
      "pedido": {
        "sucursal": 1,
        "cliente": 15,
        "moneda": 1,
        "tipo_pedido": 2,
        "persona_pagos": "Pagos Mesa",
        "correo_facturas": "mesa@cliente.com",
        "telefono_pagos": "8111111111",
        "oc": "OC-123",
        "forma_pago": "03",
        "metodo_pago": "PUE",
        "uso_cfdi": "G03",
        "direccion_envio": "Calle Entrega 456",
        "iva": 16
      },
      "detalle": [
        {
          "id": 123,
          "producto": 77,
          "precio_lista": "120.00",
          "precio_unitario": "110.00",
          "costo_unitario": "80.00",
          "tallas": [
            {
              "talla": 4,
              "cantidad": 3,
              "lleva_bordado": true,
              "bordado_config": { "ubicaciones": [{ "codigo": "PE" }] }
            }
          ]
        }
      ],
      "servicios_extras": [
        {
          "nombre": "Urgencia",
          "monto": "50.00",
          "cantidad": 2,
          "visible_en_factura": false
        }
      ]
    }
    ```

  - Efecto:
    - actualiza el `Pedido` completo sin regenerar el folio
    - actualiza el encabezado y **edita sobre los mismos renglones existentes** del pedido cuando éstos se identifican por `id`
    - recalcula `subtotal` y `gran_total` del pedido desde los renglones y servicios extra guardados (#1832, ver "Pedidos" › **Totales**); si el body los trae, se ignoran sin error. Lee los de la respuesta
    - refleja esos mismos cambios a la `Cotizacion` relacionada para que ambos documentos queden con match; sus tallas quedan con el precio que tiene cada talla del pedido (#1836). Al editarse aquí, el pedido pone en cada talla el `precio_unitario` de su renglón. La cotización queda con sus totales recalculados de sus renglones, con la misma cuenta (#1832)
    - actualiza `aprobado_snapshot` de la cotización
    - **no toca inventario**, no genera `MovimientoInventario` y no requiere `aceptar-cambios`
    - responde `200` con `pedido`, `cotizacion`, `sincronizado=true` y `modo="estricto_contable_operativo"`
  - Restricciones duras:
    - si el usuario autenticado no es Mesa de Control ni admin/superuser, responde `400` con `{"permiso": "Acción disponible solo para mesa de control."}`
    - si el pedido no tiene `cotizacion` relacionada, responde error `400`
    - si el pedido tiene documentos contables, operativos o logísticos ligados, responde error **`409 Conflict`** con payload amigable para frontend
    - si se intenta **quitar** renglones/tallas/servicios extras ya existentes desde este endpoint, responde error `400`
    - si las tallas nuevas suman menos piezas que lo ya programado en `programacion_conf`, responde `400 {"detalle": "El pedido quedaría con N piezas y tiene M programadas. Ajusta la programación primero."}` y no guarda nada; primero se baja la programación con `PATCH .../programar/` (#918)
    - contra los importes recalculados (#1832), sin guardar nada: `anticipo` mayor al `gran_total` → `400 {"pedido": {"anticipo": ["El anticipo no puede ser mayor al total"]}}`; `descuento_global` mayor al `subtotal` → `400 {"pedido": {"descuento_global": ["El descuento global no puede ser mayor al subtotal"]}}`; `descuento_global` o un cargo (`ieps`, `envio`, `programa_bordados`, `bordado_pantalones_extras`, `serigrafia`, `reflejante`, además de `flete`, `seguros` y `anticipo`) negativo → `400 {"pedido": {"envio": ["Debe ser mayor o igual a 0"]}}`
  - Ejemplo de bloqueo (`409`):

    ```json
    {
      "pedido_id": 45,
      "folio": "P-000045",
      "editable": false,
      "modo": "estricto_contable_operativo",
      "requiere_ids_detalle": true,
      "permite_eliminar_renglones": false,
      "permite_eliminar_tallas": false,
      "permite_eliminar_servicios_extras": false,
      "requiere_cancelacion_previa": true,
      "codigo": "pedido_con_bloqueos",
      "mensaje": "El pedido tiene documentos operativos/contables/logísticos ligados. Deben cancelarse o darse de baja manualmente antes de editarlo desde mesa de control.",
      "bloqueos": [
        {
          "tipo": "factura_emitida",
          "id": 88,
          "folio": "FAC-000088",
          "estatus": "Emitida",
          "accion_requerida": "Cancelar la factura o emitir la nota de crédito correspondiente antes de editar el pedido."
        }
      ],
      "tipos_bloqueo": ["factura_emitida"]
    }
    ```

  - Documentos que bloquean la edición estricta:
    - factura emitida o detalle de factura ligado al `PedidoDetalle`
    - nota de crédito ligada al detalle facturado
    - órdenes de bordado activas
    - órdenes de reflejante activas
    - órdenes de corte de manga activas
    - órdenes de producción activas
    - pickings no cancelados
    - reservas de inventario activas por detalle o por talla
  - Regla operativa obligatoria:
    - **antes de editar el pedido**, mesa de control debe cancelar o dar de baja manualmente los documentos ligados
    - cancelar sólo por estatus no siempre basta; en producción las órdenes canceladas pero aún `activo=true` siguen amarrando el pedido, por lo que debe aplicarse la baja/cancelación según el módulo correspondiente
  - Objetivo del modo estricto:
    - evitar borrado en cascada de renglones ligados a producción, WMS o finanzas
    - preservar integridad contable y trazabilidad operativa del folio `P`
  - Nota de integración:
    - el `GET /api/v1/ventas/pedidos/{id}/` ya devuelve `detalles[].id` y `tallas[]`, así que el frontend puede reutilizar ese payload para construir el body de edición sin tener que inventar IDs o hacer mapeos especiales
### Programar pedido (parcialidades de entrega, una vez aceptado)

> **EC-750:** `GET` y `PATCH /pedidos/{id}/programar/` responden `400 {"fecha_confirmacion": ...}` si el pedido no está confirmado y `400 {"estatus": ...}` si está CANCELADO. Vaciar `fecha_confirmacion` con `PATCH /pedidos/{id}/` en un pedido que ya tiene programaciones responde `400`: primero se quita la programación.

Una vez que el pedido ya fue aceptado/autorizado, mesa de control reparte sus piezas en una o más entregas parciales por destino (bordado, embarque, etc.) — **no** reescribe renglones ni cantidades del pedido, solo registra el plan de entrega. Vive **separado** de `editar-mesa-control`: no valida los bloqueos de documentos ligados (facturas, órdenes, picking) porque no toca ningún renglón, y no sincroniza la cotización relacionada (la programación es propia del pedido).

#### `GET /api/v1/ventas/pedidos/{id}/programar/` — pantalla única

Una sola llamada con lo que hoy se ve en 3 pestañas (detalle con servicios, stock, programar). Mismo permiso que el `PATCH` (mesa de control → si no, `400`); otra empresa → `404`. Queries que no dependen del número de renglones: 5 (pedido, tallas, lo surtido, existencias y reservas); 3 si ningún renglón tiene clave de stock (sólo muestras, renglones sin producto o tallas sin variante de un producto con variantes). Más la del permiso si el usuario no es superusuario ni admin de empresa.

```json
{
  "pedido_id": 333, "folio": "P-00105-2026", "sucursal": 1,
  "almacen_surtido": "ALM-00",
  "total_piezas": 8,
  "destinos_aplicables": ["BORDADO", "EMBARQUE", "APARTADO"],
  "programacion_conf": { "programaciones": [] },
  "renglones": [
    { "pedido_detalle_talla_id": 1198, "pedido_detalle_id": 689,
      "producto": "FILIPINA MEDICA LA DAMA", "color": "MARINO",
      "talla": "G", "sku": "1022703G", "variante_id": 1564, "pendiente_sku": false, "es_muestra": false,
      "cantidad": 2, "surtido": 0, "servicios": ["BORDADO"], "stock_disponible": 2000, "faltante": 0 }
  ]
}
```

Es el mismo cálculo con el que el `PATCH` valida la existencia: lo que la pantalla muestra es lo que el guardado acepta.

- `sucursal`: id de la sucursal del pedido, la de `stock_disponible` (#1805). Sirve para abrir Stock digital con `?sucursal=` sin pedir el detalle. También viene en cada fila del listado `GET /pedidos/`.
- `pedido_detalle_id`: id de la partida (`PedidoDetalle`) a la que pertenece la talla; nunca `null`. Sirve para agrupar las tallas por partida (es el mismo `detalles[].id` del detalle del pedido).
- `surtido`: piezas de la talla en pickings y renglones vivos (no cancelados). Ya salieron de ALM-00 con la TR del picking, así que no piden existencia. Una consulta agrupada para todo el pedido.
- `stock_disponible`: existencia en el **ALM-00 (PRODUCTO TERMINADO) de la sucursal del pedido** menos reservas `ACTIVA` de otros pedidos en ese mismo almacén. Con variante se mide la variante; sin variante, el producto (filas de existencia sin variante, misma clave que WMS), pero **sólo si el producto no tiene ninguna variante** (activa o no) en la empresa del pedido. Son piezas enteras: una existencia fraccionaria se trunca. Una muestra se mide por su SKU de muestra (existencia por `variante_produccion`, ver Operaciones de Inventario): `0` hasta que se le da entrada. `null` si la muestra aún no tiene SKU generado, el renglón no tiene producto, o no tiene variante y su producto sí tiene variantes (talla sin resolver, ver issue #731).
  - **Reparto entre renglones que comparten clave (EC-644):** el stock de una clave (misma variante, o mismo producto sin variantes — p. ej. varias tallas de un producto sin variantes, o la misma variante en dos partidas) **se reparte entre sus renglones en el orden de captura** (`pedido_detalle_id`, luego id de talla) **sobre lo pendiente de surtir** (`cantidad - surtido`): cada renglón recibe lo que queda después de los anteriores, así que la suma de piezas cubiertas nunca excede el disponible. Ej.: disponible 15 y CH/M/G de 10 → CH `15`/`0`, M `5`/`5`, G `0`/`10`. Los renglones `null` no consumen el stock de la clave.
- `faltante`: `max(cantidad - surtido - stock_disponible, 0)`, con el `stock_disponible` ya repartido; `null` igual que arriba.
- `servicios`: `BORDADO`, `REFLEJANTE`, `CORTE_MANGA`, `CAMBIO_TALLA` que lleva esa talla.
- `pendiente_sku`: `true` en una talla de catálogo (no muestra) sin variante de un producto que sí tiene variantes (#731), o una muestra sin SKU de producción vinculado (`sku: null`). No suma consultas. Esas piezas no se programan a `BORDADO`/`REFLEJANTE`/`CORTE_MANGA`/`EMBARQUE` (ver `PATCH`).
- Front: pinta la tabla de `renglones`, el `<select>` de destino con `destinos_aplicables`, precarga `programacion_conf.programaciones` y guarda con el `PATCH` de abajo.

- **Endpoint**: `PATCH /api/v1/ventas/pedidos/{id}/programar/`
- Permiso: mesa de control (`is_superuser`, `is_admin_empresa`, o rol activo de Mesa de Control) — mismo criterio que el resto de esta sección.
- Body — **reemplaza completo** el plan de programación anterior (no hace merge/append):
  ```json
  {
    "programaciones": [
      { "destino": "BORDADO", "cantidad": 150, "comentarios": "urgente, cliente pidió cambio de color" },
      { "destino": "EMBARQUE", "cantidad": 100 }
    ]
  }
  ```
  - `destino`: uno de `BORDADO`, `REFLEJANTE`, `CORTE_MANGA`, `EMBARQUE`, `APARTADO`. Otro valor responde `400` con el detalle de valores permitidos.
  - `cantidad`: entero, mínimo 1.
  - `comentarios`: texto libre, **opcional**, hasta 500 caracteres. Es por parcialidad (por renglón), no uno solo para todo el PATCH — cada destino/cantidad lleva su propia nota. Si no se manda, se guarda como `""`.
  - `programaciones` puede ir vacío (`[]`) para **limpiar** la programación existente.
  - Validación dura: la suma de todas las `cantidad` no puede exceder el total de piezas **programables** del pedido — si se excede, `400` con el detalle de cuánto se mandó vs. cuánto hay. `total_piezas` incluye **todas** las tallas, también las líneas de **muestra** (`PedidoDetalle.producto_nombre_externo` puesto): un pedido de solo muestras se puede programar. En el `GET` cada renglón trae `es_muestra` para distinguirlas en el diálogo.
  - **Validación dura de destinos**: `BORDADO`/`REFLEJANTE`/`CORTE_MANGA` sólo se aceptan si el pedido realmente tiene al menos una talla con ese servicio (`lleva_bordado`/`lleva_reflejante`/`lleva_corte_manga=True`) — si no, `400`:
    ```json
    { "programaciones": "Este pedido no lleva estos servicios, no se puede programar: BORDADO." }
    ```
    Tallas pendientes de SKU: lo programado a `BORDADO`/`REFLEJANTE`/`CORTE_MANGA`/`EMBARQUE` no puede exceder las piezas **con SKU** que llevan ese destino (`EMBARQUE`: todas las tallas; el resto: las que llevan el servicio). Si se excede y hay tallas `pendiente_sku` en ese alcance, `400` con cada renglón y talla:

    ```json
    { "programaciones": "No se pueden programar tallas pendientes de SKU. EMBARQUE: programas 7 pzs y solo 0 tienen SKU. Pendientes de SKU: renglón 54 (FILIPINA ...) talla CH [pedido_detalle_talla_id=116], ..." }
    ```

    `APARTADO` no se valida. Una consulta extra en el `PATCH`, sólo si se programa alguno de esos destinos.

    Es todo o nada: si mandas un destino válido junto con uno inválido en el mismo PATCH, no se guarda ninguno. `EMBARQUE`/`APARTADO` son logística genérica y siempre se aceptan, sin importar qué lleve el pedido. Ver `destinos_aplicables` abajo para saber de antemano qué destinos mandar.
  - **Validación dura de existencia: programar exige existencia real en ALM-00.**
    - Lo programado a cada destino, menos lo que almacén ya surtió ahí, tiene que estar cubierto por el ALM-00 de la sucursal del pedido. Se mide igual que `stock_disponible` del `GET`: mismo reparto, sobre lo pendiente de surtir.
    - `BORDADO`/`REFLEJANTE`/`CORTE_MANGA` se cubren solo con tallas que llevan ese servicio; `EMBARQUE`/`APARTADO`, con cualquiera. Se revisa cada combinación de servicios: dos destinos no se apoyan en las mismas piezas.
    - Lo surtido en pickings viejos sin destino cuenta contra el total, como en el tope del picking: ningún grupo de destinos pide más que la demanda total menos esas piezas.
    - Si no alcanza, responde `400` y no guarda nada:
      ```json
      {
        "programaciones": "Sin existencia suficiente en ALM-00 para programar. BORDADO: programas 115 pzs por surtir y solo hay existencia para 0. Faltan: 1022703G (G) 2 pzs, ... y 33 más.",
        "existencias": [
          { "pedido_detalle_talla_id": 1198, "pedido_detalle_id": 689, "sku": "1022703G",
            "producto": "FILIPINA MEDICA LA DAMA", "talla": "G", "requerido": 2, "disponible": 0, "faltante": 2 }
        ]
      }
      ```
    - `programaciones` es el texto de siempre, que el diálogo ya muestra. `existencias` lista cada talla con faltante de los destinos que no alcanzan:
      - `requerido`: lo pendiente de surtir de la talla;
      - `disponible`: su `stock_disponible` del `GET`, o `null` si no tiene clave de stock (talla sin SKU);
      - `faltante`: lo que no se cubre.
    - Se puede programar en parte, hasta lo cubierto. **Bajar, quitar o solo cambiar comentarios no pide existencia**: se valida solo si algún destino sube respecto a lo guardado.
    - Programar **no reserva ni mueve inventario**. Dos pedidos pueden validarse contra las mismas piezas; el picking vuelve a validar la existencia física al surtir.
    - Una entrada en ALM-00 (p. ej. `operaciones/ajuste/` con `motivo_clave=CARGA_INICIAL`) habilita programar en ese momento.
    - Consultas extra solo si algún destino sube: 4 fijas (tallas, lo surtido, existencias y reservas; 5 con muestras), sin importar el número de tallas.
  - `fecha`, `usuario_id` y `usuario_nombre` **no se envían** — el servidor los sella solos por cada renglón de programación (igual que el resto de la auditoría de la API); si el body los incluye, se ignoran en silencio.
- **Respuesta** (`200`):
  ```json
  {
    "pedido_id": 45,
    "total_piezas": 250,
    "total_parcialidades": 2,
    "programacion_conf": {
      "programaciones": [
        {
          "destino": "BORDADO",
          "cantidad": 150,
          "comentarios": "urgente, cliente pidió cambio de color",
          "fecha": "2026-01-10T16:32:00.000000+00:00",
          "usuario_id": 12,
          "usuario_nombre": "Ana Torres"
        },
        {
          "destino": "EMBARQUE",
          "cantidad": 100,
          "comentarios": "",
          "fecha": "2026-01-10T16:32:00.000000+00:00",
          "usuario_id": 12,
          "usuario_nombre": "Ana Torres"
        }
      ]
    }
  }
  ```
- `programacion_conf` también viaja tal cual en `GET /api/v1/ventas/pedidos/{id}/` (es de solo lectura ahí — ver nota en el `Meta` de `PedidoSerializer` — así que un `PATCH` genérico al pedido no puede pisarlo; solo este endpoint lo escribe). El listado `GET /pedidos/` **no** lo trae desde #1741: ahí la programación va sólo en `parcialidades`.
- **`total_parcialidades`**: cuántos renglones tiene `programacion_conf.programaciones` (`0` si no se ha programado nada). No es un campo nuevo en BD, se cuenta al vuelo. **Ya viene incluido** en `GET`/`PATCH` de `/pedidos/{id}/` y en el listado `GET /pedidos/` (la pestaña de "Programación de pedidos") — no hace falta llamar a `/programar/` para verlo.
- **`parcialidades`**: el mismo arreglo `programacion_conf.programaciones`, expuesto también como campo de nivel superior (`[]` si no se ha programado nada) — para que el frontend pinte "una línea por parcialidad" sin tener que leer el JSON anidado de `programacion_conf`. Cada item: `{ "destino", "cantidad", "comentarios", "fecha", "usuario_id", "usuario_nombre" }`. Disponible en `GET`/`PATCH` de `/pedidos/{id}/` y en el listado `GET /pedidos/` (donde es la única copia de la programación, #1741) — **no** en la respuesta de `PATCH /pedidos/{id}/programar/` (esa solo devuelve `programacion_conf`, no el serializer completo del pedido).
- **`destinos_aplicables`** (solo en `GET /api/v1/ventas/pedidos/{id}/`, detalle — no en el listado): arreglo con los destinos que tiene sentido ofrecer para ESE pedido, según lo que realmente lleva. `EMBARQUE`/`APARTADO` siempre están; `BORDADO`/`REFLEJANTE`/`CORTE_MANGA` solo si el pedido tiene al menos una talla con ese servicio marcado. Ejemplo, un pedido que solo lleva corte de manga:
  ```json
  { "destinos_aplicables": ["CORTE_MANGA", "EMBARQUE", "APARTADO"] }
  ```
  Úsalo para armar el `<select>` de destino en el formulario de programación — así mesa de control no puede ni intentar seleccionar un servicio que el pedido no pidió (el backend lo rechazaría de todas formas, pero evita el viaje redondo y el mensaje de error).
- Uso recomendado en Next.js: pantalla de "programar entregas" con filas dinámicas `destino` (el `<select>` limitado a `destinos_aplicables`) + `cantidad` + `comentarios` (opcional); mostrar el total de piezas del pedido (de `GET /pedidos/{id}/` o de la respuesta de este mismo endpoint) para validar en el cliente antes de enviar, aunque el backend igual lo revalida.

### Estatus, cancelación y baja del pedido (#250)

Mismo `PATCH /api/v1/ventas/pedidos/{id}/` y mismo `DELETE` de siempre; solo cambian las reglas.

- Entre `1` BORRADOR, `2` POR AUTORIZAR, `3` AUTORIZADA y `4` EN PROCESO: libre, como antes.
- Pasar a `5` CANCELADO: solo mesa de control / `is_admin_empresa` / superusuario (`400 {"permiso"}`). Rechazado si el pedido tiene picking no cancelado o facturas vigentes → `400 {"estatus"}` (cancélalos primero).
- `5` CANCELADO es terminal: cualquier otro estatus → `400 {"estatus"}`.
- Pedido CANCELADO: crear picking → `400 {"pedido"}`; facturar (`onboarding`, `desde-pedido`) → `400 {"pedido"}`.
- `activo` ya no se escribe por PATCH (se ignora). La baja es `DELETE`, solo mesa de control → `400 {"permiso"}` para el resto.
- El snapshot fiscal sigue editable por PATCH. `subtotal` y `gran_total` ya no: el servidor los recalcula desde los renglones en cada guardado e ignora los del body (#1832, ver **Totales** arriba).

#### Cancelar: pre-orden y OC ligadas — `POST /api/v1/ventas/pedidos/{id}/cancelar/`

Body `{"motivo": "..."}` (obligatorio; falta o más de 500 caracteres → `400 {"motivo"}`). Además de devolver inventario y liberar reservas, en la misma transacción:

- **OC ligadas** (`pedido` o `pedidos`): si alguna está en `1` Borrador o `2` Por autorizar → `400 {"ordenes_compra": "Tiene OC en borrador o por autorizar: OC-1, #2. Cancélalas o autorízalas primero.", "ordenes_compra_bloqueantes": [{"id": 1, "folio": "OC-1", "estatus": 1}, {"id": 2, "folio": null, "estatus": 2}]}` (EC-973: el texto no cambia; la lista trae cada OC bloqueante, `folio` `null` si no tiene, ordenadas por id); compras la cancela o autoriza primero. Las autorizadas / parcialmente recibidas **no se cancelan solas**: quedan con `pedido_cancelado: true`, `fecha_pedido_cancelado`, `pedido_cancelado_origen` (id del pedido que la causó; con OC multi-pedido, cuál se canceló) y `pedido_cancelado_origen_folio` (visibles en `GET /api/v1/compras/ordenes/`, sin consultas extra) para que compras decida. La marca deja historial en la OC (`HistoricalOrdenCompra`, con el usuario y el motivo "Pedido X cancelado") y un renglón en su bitácora (`tipo=orden_compra`: de su estatus a "Pedido cancelado", `estatus_codigo` `PEDIDO_CANCELADO`, origen el pedido) (#1404).
- **Pre-orden abierta** del pedido: se cancela (evento `cancelada` con el motivo). Necesidades `pendiente` → `cancelada`; las ya en una OC → `huerfana`.
- Respuesta `200` agrega `pre_ordenes_canceladas: [{id, necesidades_liberadas, necesidades_huerfanas}]` y `ordenes_compra_marcadas: [{id, folio}]`; lo mismo queda en el `AuditoriaEvento` `CANCELAR` del pedido.

### Clasificar pedido (widget liviano en el detalle)

Los **dos únicos campos manuales** que llena mesa de control directamente sobre el documento maestro del pedido: `clasificacion` y `fecha_confirmacion` (compromiso de entrega). **No es un endpoint nuevo** — viajan en el mismo `PATCH /api/v1/ventas/pedidos/{id}/` que ya usa el resto de la edición del pedido; el backend solo exige mesa de control cuando el body incluye alguno de esos dos campos.

- **Endpoint**: `PATCH /api/v1/ventas/pedidos/{id}/` (el de siempre).
- Body — solo agrega estas claves a lo que ya mandas:
  ```json
  { "clasificacion": "B", "fecha_confirmacion": "2026-01-05T10:00:00Z" }
  ```
  - `clasificacion`: uno de `A`, `B`, `C`, `D`, `E`, `F`, `X` (`Pedido.Clasificacion`). Se puede mandar solo.
  - `fecha_confirmacion`: datetime ISO, 100% manual — el backend no la calcula ni la infiere. También se puede mandar solo, sin tocar `clasificacion`.
- **Permiso**: si el body incluye `clasificacion` y/o `fecha_confirmacion`, el usuario debe ser `is_superuser`, `is_admin_empresa` o tener rol activo de Mesa de Control — si no, **todo el PATCH se rechaza** (`400 {"permiso": "Acción disponible solo para mesa de control."}`), incluido cualquier otro campo que hayas mandado junto en el mismo body. El resto de campos del pedido (sin estos dos) sigue editable normal por cualquiera con acceso al pedido — el gate solo mira estas dos claves.
- **Totales (#1832)**: como todo guardado, este `PATCH` recalcula `subtotal` y `gran_total` (ver "Pedidos" › **Totales**): en un pedido guardado antes de #1832 pueden cambiar, y la respuesta trae los nuevos. No revisa el `anticipo` guardado (el body no trae montos), pero sí el tope del descuento: si el `descuento_global` guardado ya es mayor al subtotal de los renglones, responde `400 {"descuento_global": ["El descuento global no puede ser mayor al subtotal"]}` y no guarda la clasificación.
- **Respuesta** (`200`): el detalle completo del pedido de siempre, que ya incluye:
  ```json
  {
    "id": 45,
    "clasificacion": "B",
    "fecha_confirmacion": "2026-01-05T10:00:00Z",
    "fecha_entrega_min": "2026-01-06",
    "fecha_entrega_max": "2026-01-09",
    "...": "resto de campos del pedido, sin cambios"
  }
  ```
- **`fecha_entrega_min` / `fecha_entrega_max`**: se calculan en el servidor a partir de `clasificacion` + `fecha_confirmacion` del pedido (si aún no tiene confirmación, desde `created_at`) — **no son campos editables ni columnas en BD**, se recalculan en cada lectura (`ventas/services/clasificacion_service.py`) y **ya vienen incluidas en cualquier `GET`/`PATCH` de `/pedidos/{id}/`**, no solo cuando cambias la clasificación. Rangos usados:
  | Clasificación | Rango |
  |---|---|
  | A | 2 a 5 días |
  | B | 5 a 8 días |
  | C | 5 a 15 días |
  | D | 4 a 6 semanas |
  | E | 6 a 8 semanas |
  | F | 8 a 10 semanas |
  | X | Sin fecha de entrega (solo para facturar) — ambos campos vienen `null` |
  - Si el pedido todavía no tiene `clasificacion`, ambos campos vienen `null`.
- Uso recomendado en Next.js: el widget de mesa de control en el detalle del pedido (un `<select>` de clasificación + un date picker de confirmación) hace un `PATCH` normal al mismo pedido que ya está cargado en pantalla; al llegar la respuesta, lee `fecha_entrega_min`/`fecha_entrega_max` para mostrar el rango sin ninguna llamada adicional.

### Controles de mesa de control sobre el flujo (retención, candado de programación, detenidos)

Mesa de control (departamento `MESACONTROL`, admin de empresa o superuser) decide **qué y cuándo arranca** el trabajo de los operadores. Además de autorizar, clasificar, confirmar y programar, tiene estos controles:

#### Retener un pedido — `POST /api/v1/ventas/pedidos/{id}/retener/`

Congela el pedido **sin cancelarlo** (crédito vencido, el cliente pidió esperar, cambio por confirmar).

- Body `{"motivo": "Crédito vencido"}` (obligatorio; más de 500 caracteres → `400 {"motivo"}`, ya no se corta). Sin motivo → `400 {"motivo": "Indica el motivo de la retención."}`.
- Ya retenido → `400 {"pedido": "El pedido ya está retenido."}`; cancelado → `400`. Sin ser mesa de control → `403`. Otra empresa → `404`.
- `200 {"id", "folio", "retenido": true, "motivo_retencion", "fecha_retencion", "retenido_por"}`.
- **Mientras está retenido nadie inicia trabajo nuevo sobre él** y cada intento responde `400` con el mismo texto (`"El pedido P-00178-2026 está retenido por mesa de control: Crédito vencido. Pide a mesa de control que lo libere."`):
  - almacén: crear picking (`pickings/onboarding/` y alta), crear packing, crear despacho;
  - producción: crear OB, OR, OCM y OP (incluido `pre-ordenes/{id}/crear-op/`, también si el retenido es uno de los pedidos ligados a un resurtido). En `crear-op/` un pedido del resurtido **cancelado, dado de baja o de otra sucursal** no bloquea: la OP se crea sin ligarlo y la respuesta lo lista en `pedidos_omitidos: [{"id", "folio", "motivo"}]` (`[]` si no hubo).
- Las altas de packing, despacho, OB, OR y OCM revisan el pedido **sobre su fila bloqueada** (un `cancelar/` o `retener/` simultáneo no se cuela): retenido → el `400` de arriba; cancelado o dado de baja → `400 {"pedido": "El pedido P-… está cancelado o dado de baja."}`; si ya no existe → `400 {"pedido": "Pedido no encontrado o sin acceso."}` (antes `500`, #1368). Lo mismo al cancelar picking, packing o despacho de un pedido que ya no existe. El alta de resurtido (`POST pre-ordenes/` con `pedidos`) solo acepta pedidos activos, no cancelados y de la sucursal del resurtido (`400 {"pedidos": ...}`).
- Lo que ya estaba abierto **no se detiene** (avances de órdenes, pickings ya creados). Si hay que deshacerlo, se cancela con su endpoint (ver *WMS - Cancelaciones*).
- Programar, clasificar y confirmar siguen permitidos (es planeación, no trabajo).

#### Liberar — `POST /api/v1/ventas/pedidos/{id}/liberar/`

- Body opcional `{"comentario": "Pagó"}`. No retenido → `400 {"pedido": "El pedido no está retenido."}`.
- `200` con `retenido: false` y `motivo_retencion: ""`, `fecha_retencion: null`, `retenido_por: null`. El pedido sigue su flujo donde iba.
- Retener y liberar dejan un `AuditoriaEvento` (`modulo="ventas"`, `accion="RETENER"`/`"LIBERAR"`, con motivo, quién y cuándo).
- **Rastreo:** además, cada retener/liberar deja un renglón en la bitácora de documentos del pedido, visible en `GET /api/v1/auditoria/documentos/?tipo=pedido&documento_id={id}` y en `linea-tiempo/`: `accion: "estatus"`, `estatus_anterior`/`estatus_nuevo` `"Activo"` ↔ `"Retenido"`, `estatus_codigo` `"RETENIDO"`/`"LIBERADO"`, con el usuario. El `estatus` del pedido no cambia.
- **Onboardings:** un pedido retenido **no aparece** como candidato en `wms/pickings/onboarding/`, `wms/packings/onboarding/` (sus pickings), `wms/despachos/onboarding/` (sus packings) ni en los onboardings de bordado, reflejante y corte de manga. Al liberarlo vuelve a aparecer.

Campos: `retenido`, `motivo_retencion`, `fecha_retencion`, `retenido_por` en el detalle `GET /pedidos/{id}/`; `retenido` y `motivo_retencion` en el listado `GET /pedidos/`. Son de **solo lectura** en `PATCH /pedidos/{id}/` y en `editar-mesa-control/`: solo cambian con `retener/` y `liberar/`.

#### Candado al reprogramar — `PATCH /api/v1/ventas/pedidos/{id}/programar/`

Lo que almacén **ya surtió** hacia un destino (pickings y líneas no cancelados, por `programacion_destino`) no puede quedar sin programación. Programar menos piezas que lo surtido en un destino (o quitar ese destino) responde:

```json
400 {"programaciones": "No puedes programar menos de lo que almacén ya surtió (APARTADO: 1 pzs ya surtidas, 0 programadas). Cancela primero el picking."}
```

Subir cantidades, agregar destinos o cambiar comentarios no cambia. Para bajar por debajo de lo surtido: primero `POST /api/v1/wms/pickings/{id}/cancelar/`.

#### Detenidos: filtros y KPIs

- `GET /api/v1/ventas/pedidos/?retenido=true|false` — pedidos retenidos (o no).
- `GET /api/v1/ventas/pedidos/?sin_surtir=true|false` — **programados, no cancelados y sin un solo picking vivo**: trabajo que mesa ya liberó y almacén todavía no toma.
- `GET /api/v1/ventas/pedidos/kpis-mesa/` agrega `retenidos` (vigentes retenidos) y `sin_surtir` (mismo criterio que el filtro), en la misma consulta agrupada de siempre. Ambos filtros también aplican a `kpis-mesa/` y `exportar/`.

#### Cancelar trabajo de operadores

Mesa de control puede cancelar picking, packing y despacho, y revertir TR (`POST /api/v1/wms/.../cancelar/`, `.../revertir/`) sin ser admin. Ver *WMS - Cancelaciones*. Las órdenes de producción se cancelan desde producción, con su propio permiso.

### Programación de pedidos (tab de mesa de control)

Pantalla de cola para mesa de control: una tabla con todos los pedidos y su estado de clasificación/programación, para saber de un vistazo cuáles faltan por atender. **No es un endpoint nuevo** — es el mismo `GET /api/v1/ventas/pedidos/` de siempre (el listado que ya usa Ventas), con columnas y filtros agregados. Ventas sigue viendo su tabla igual; esto es la misma llamada, otra pestaña en el frontend con otras columnas/filtros.

- **Endpoint**: `GET /api/v1/ventas/pedidos/` (el de siempre).
- **Columnas nuevas en cada renglón** (además de las que ya existían — `folio`, `cliente_nombre`, `gran_total`, etc.):
  ```json
  {
    "id": 45,
    "oc": "OC-123",
    "estatus": 4,
    "estatus_display": "EN PROCESO",
    "clasificacion": "B",
    "clasificacion_display": "B - 5 a 8 días",
    "fecha_confirmacion": "2026-01-05T10:00:00Z",
    "fecha_entrega_min": "2026-01-06",
    "fecha_entrega_max": "2026-01-09",
    "codigo_postal": "64000",
    "cliente_codigo_postal": "44100",
    "total_parcialidades": 1,
    "parcialidades": [
      { "destino": "BORDADO", "cantidad": 150, "comentarios": "urgente", "fecha": "...", "usuario_id": 12, "usuario_nombre": "Ana Torres" }
    ]
  }
  ```
  - `clasificacion`/`clasificacion_display`/`fecha_confirmacion`/`fecha_entrega_min`/`fecha_entrega_max`: mismo significado y mismo cálculo que en el detalle del pedido (ver "Clasificar pedido" arriba) — `null` si el pedido aún no tiene clasificación.
  - `codigo_postal` y `cliente_codigo_postal` (#1808): `codigo_postal` es el C.P. de envío capturado en el pedido, el de la columna **C.P.** de Mesa de Control (como `codigo_postal` en el listado de cotizaciones); `cliente_codigo_postal`, el C.P. fiscal del cliente congelado en el pedido (el del CFDI). Tal como están guardados (`null` si faltan; un dato viejo puede traer `""`), sin consulta extra y también para quien no ve importes. Antes el listado no traía ningún C.P. y la columna salía vacía.
  - `moneda_codigo` (EC-1149): código ISO de `moneda` (que sigue siendo el id), el mismo de `exportar/`. Sin consulta extra y también para quien no ve importes.
  - Sin `programacion_conf` (#1741): era el mismo arreglo que `parcialidades` y la programación viajaba dos veces por pedido. El JSON crudo sigue en el detalle `GET /pedidos/{id}/` y en `GET`/`PATCH /pedidos/{id}/programar/`.
  - `piezas_programables`: total de piezas programables del pedido, **muestras incluidas** — el mismo `total_piezas` que regresa `GET`/`PATCH /pedidos/{id}/programar/`. Para mostrar "programado X de Y" (X = suma de `parcialidades[].cantidad`). Hoy coincide con `piezas`.
  - `piezas_muestra`: piezas de líneas de muestra (`es_muestra`), `0` si no tiene. `piezas_muestra == piezas` (y > 0) → "Solo muestras"; `0 < piezas_muestra < piezas` → "Con muestras".
  - `piezas_surtidas`: entero, suma de lo surtido por todos los pickings del pedido (picking y renglón no cancelados) — el mismo número que `tracker_picking.total_surtido` del detalle. `0` si no se ha surtido nada. Se calcula en la misma consulta del listado.
  - `total_parcialidades`: cuántos renglones tiene `parcialidades` — para no obligar al frontend a contar el arreglo él mismo.
  - **`parcialidades`**: `programacion_conf.programaciones` tal cual, en top-level (`[]` si no se ha programado nada; cada renglón incluye `comentarios`) — **para armar la tabla de "Programación de pedidos" con una línea por parcialidad**: por cada pedido con `total_parcialidades > 1`, itera `parcialidades` y pinta un renglón por cada una (repitiendo `folio`/`cliente_nombre`/etc. del pedido padre), en vez de una sola línea por pedido. Es la única copia de la programación en el listado (#1741).
- **Filtros nuevos** (solo aplican en este listado, `?query_param` de siempre — no rompen el detalle del pedido):
  - `?estatus=3` o `?estatus=3,4` — uno o varios estatus separados por coma (mismos códigos de `Pedido.CHOICES_ESTATUS`: 1 BORRADOR, 2 POR AUTORIZAR, 3 AUTORIZADA, 4 EN PROCESO, 5 CANCELADO). Un valor no entero responde `400 {"estatus": ["Debe ser un entero válido."]}` y uno inexistente `400 {"estatus": ["Estatus inexistente."]}` (`estatus_param`).
  - `?sin_clasificar=true` — solo pedidos con `clasificacion` vacía (la cola de "pendientes por clasificar").
  - `?programado=true` — solo pedidos con al menos una entrada en `programacion_conf.programaciones` (ya se les corrió `PATCH /pedidos/{id}/programar/` con al menos un destino/cantidad). Un pedido programado y luego "limpiado" (`programaciones: []`) **no** cuenta como programado — vuelve a quedar fuera de este filtro.
  - `?con_muestras=true` — solo pedidos con al menos una línea de muestra.
  - `?cliente={id}`, `?sucursal={id}`, `?vendedor={id}` (vendedor de la cotización de origen; los pedidos sin cotización no tienen) y `?fecha_desde=`/`?fecha_hasta=` (`YYYY-MM-DD`, sobre el día local de `created_at`, ambos inclusive) (#948). Un id que no es entero, una fecha inválida o `fecha_desde` posterior a `fecha_hasta` → `400` con el nombre del parámetro; un id de otra empresa o inexistente no trae filas.
  - `?search=` busca en los mismos campos que `?q=` (folio, OC y nombre, razón social o RFC del cliente), pero por palabras: `?search=acme norte` exige las dos en cualquiera de los campos; `?q=` busca la frase completa (#948, antes `search` se ignoraba).
  - `?q=` con dígitos ASCII, con o sin `#` delante y con o sin ceros a la izquierda (`123`, `#123`, `# 123`, `000123`), también trae el pedido con ese `id` (#1864): el `#<id>` que se pinta en un pedido sin folio. Igual en `kpis-mesa/` y `exportar/`, siempre dentro del alcance (empresa, `mis_pedidos`); `search` no busca por id.
  - Se pueden combinar entre sí y con los filtros que ya existían (`?q=`/`?folio=`, `?mis_pedidos=true`). Todos están en el OpenAPI (`/api/schema/`).
- **Dos vistas típicas para el frontend, misma llamada**:
  - **Cola de pendientes** (todo lo que falta atender): `GET /pedidos/?estatus=3,4` — clasificación y programación pueden venir vacías, esa es la tabla de "qué falta".
  - **Tabla separada de ya programados**: `GET /pedidos/?estatus=3,4&programado=true` — solo los que ya tienen algo en `programacion_conf`, con su info completa en `parcialidades` (destino, cantidad, quién y cuándo lo programó).
- Cada renglón es de solo lectura en estas tablas; para editar (clasificar, confirmar fecha, programar), se abre el detalle del pedido y se usa el `PATCH`/`programar` normal descritos arriba.

---

### Pedidos programados por parcialidad — `GET /api/v1/ventas/pedidos/parcialidades/` (EC-1048)

Una fila por **parcialidad** (un elemento de `programacion_conf.programaciones`) de los pedidos **AUTORIZADA (3) y EN PROCESO (4)** de la empresa activa, paginada, filtrada y ordenada en el servidor. Reemplaza bajar `pedidos/?estatus=3,4&programado=true` completo y aplanarlo en el navegador: mismas filas, mismo `indice` y `total_parcialidades` (sólo cuentan los elementos que son objeto, como `getProgramacionesValidas` del front). Las parcialidades no tienen tabla: se leen de la vista SQL `pedido_parcialidades` (migración `ventas.0067`), que expande el JSON en cada consulta; `programar` no cambia.

- **Permiso**: `R-MESACONTROL` o `R-MESACONTROL-PEDIDOS` (superusuario y admin de empresa siempre); sin ellos, `403`. Alcance: `pedidos_visibles` (empresa activa, superusuario incluido; sin empresa, vacío).
- **Siempre paginado**: `{count, total_pedidos, next, previous, results}`. `count` = parcialidades, `total_pedidos` = pedidos distintos del conjunto filtrado. `limit` por defecto **50**, tope **500**; `limit`/`offset` inválidos → `400`.
- **Fila**:
  - Parcialidad: `id` (`"<pedido_id>-<indice>"`), `pedido_id`, `indice` (desde 0), `total_parcialidades`, `destino`, `cantidad`, `comentarios` (`""` si falta), `fecha`, `usuario_nombre` (`fecha`/`usuario_nombre` `null` en datos viejos sin sello).
  - Pedido (se repite en sus filas): `ultima_programacion` (la `fecha` más reciente de sus parcialidades) y `ultima_programacion_usuario` (el usuario de ésa), `folio`, `oc`, `estatus`, `estatus_display`, `cliente_id`, `cliente_razon_social` y `cliente_nombre` (#1763), los dos de la foto congelada en el pedido, como en el listado (el nombre sirve para pintar algo cuando la razón social viene vacía), `clasificacion`, `clasificacion_display`, `fecha_entrega_min`, `fecha_entrega_max` (calculadas en SQL, idénticas a las del listado), `created_at`, `fecha_confirmacion`, `subtotal`, `moneda` (id) y `moneda_codigo` (código ISO, EC-1149; también para quien no ve importes).
  - `subtotal` sólo para quien ve importes (`puede_ver_contabilidad`, EC-784); al resto se le quita del renglón, como en el listado.
- **Búsqueda**: `search` (palabras; todas deben aparecer) y `q` (la frase completa) en folio, OC, cliente (razón social, nombre y RFC del pedido, como el `?q=` del listado de pedidos; el RFC desde #1871), destino (código y etiqueta: `manga` encuentra `CORTE_MANGA`) y comentarios. Un byte nulo → `400`.
- **Filtros** (inválidos → `400`; cualquier otro parámetro → `400`):

| Parámetro | Valor | Sobre |
| --- | --- | --- |
| `cliente` | id | cliente del pedido |
| `moneda` | id (el `value` de `opciones/`) | moneda del pedido (#1762); aplica también sin permiso de importes |
| `clasificacion` | una o varias, `A,D` | pedido |
| `mes` | `AAAA-MM` | creación del pedido |
| `mes_entrega` | `AAAA-MM` o `sin_fecha` | `fecha_entrega_min` |
| `mes_programacion` | `AAAA-MM` o `sin_fecha` | `ultima_programacion` (hora de México) |
| `destino` | uno o varios de `BORDADO`, `REFLEJANTE`, `CORTE_MANGA`, `EMBARQUE`, `APARTADO` | parcialidad |
| `parcialidades` | `unica` / `varias` | `total_parcialidades` = 1 / > 1 |
| `comentarios` | `con` / `sin` | con texto que no sea sólo espacios / sin él |
| `cantidad_min` / `cantidad_max` | entero | parcialidad; mínimo inclusivo, máximo exclusivo |
| `subtotal_min` / `subtotal_max` | número | subtotal del pedido; se **ignoran** sin permiso de importes |

El subtotal no se convierte entre monedas (el pedido no guarda tipo de cambio): con pedidos en varias monedas, el rango y el orden por `subtotal` sólo comparan cifras equivalentes si se acota con `moneda` (#1762).

- **Orden** — `?ordering=` con uno o varios de `folio`, `destino`, `cantidad`, `cliente`, `entrega` (`fecha_entrega_min`), `clasificacion`, `programacion` (`ultima_programacion`), `created_at`, `subtotal` (`-` descendente; NULL al final en ambos sentidos). Otro campo → `400`. `cliente` ordena por la etiqueta del filtro de `opciones/` (#1763): `cliente_razon_social` del pedido, si no su `cliente_nombre` y, con la foto vacía, la razón social o el nombre del catálogo (sin espacios a los lados; vacío cuenta como sin dato). `subtotal` se ignora sin permiso de importes. Siempre desempata con el orden por defecto **`-created_at, -pedido_id, indice`**: las parcialidades de un pedido quedan juntas y en orden, y las páginas no repiten ni pierden filas.
- **Consultas**: permisos, un `aggregate` (`count` y `total_pedidos`) y la página; no crecen con las filas.

#### Opciones — `GET /api/v1/ventas/pedidos/parcialidades/opciones/`

Mismo permiso. Sobre **todas** las parcialidades visibles (no reaccionan a los filtros), en una consulta; cualquier parámetro → `400`. Forma de `pedidos/opciones/` (`[{value, label}]`):

```json
{
  "cliente": [{"value": 12, "label": "Alfa Textil SA"}],
  "clasificacion": [{"value": "A", "label": "A - 2 a 5 días"}],
  "mes": [{"value": "2026-11", "label": "Noviembre 2026"}],
  "mes_entrega": [{"value": "2026-12", "label": "Diciembre 2026"}, {"value": "sin_fecha", "label": "Sin fecha de entrega"}],
  "mes_programacion": [{"value": "2026-11", "label": "Noviembre 2026"}, {"value": "sin_fecha", "label": "Sin guardar"}],
  "destino": [{"value": "CORTE_MANGA", "label": "Corte de manga"}],
  "moneda": [{"value": 1, "label": "MXN"}],
  "puede_ver_importes": true
}
```

`sin_fecha` aparece sólo si hay filas sin esa fecha. Los meses van del más reciente al más antiguo; los destinos, en el orden del catálogo. `moneda` (#1762), como en `pedidos/opciones/`: `value` es el id de `?moneda=` y `label` el código (con el nombre si dos monedas comparten código), en orden alfabético.

`cliente` (#1763): una opción por cliente, con la etiqueta de `ordering=cliente` tomada de su pedido **más reciente** (mayor id) entre los que tienen parcialidades visibles. Así la opción dice lo mismo que la columna aunque el cliente haya cambiado de razón social en el catálogo; antes salía del catálogo. Se calcula con una función de ventana en la misma consulta, sin otra pasada por la vista.

## 🔐 Seguridad y Reglas

- Acciones de mesa de control (autorizar/rechazar/aceptar-cambios/rechazar-cambios/editar pedido) requieren usuario con `is_superuser`, `is_admin_empresa` o rol activo `MESA-DE-CONTROL`.
- El vendedor puede crear y editar cotizaciones dentro de la ventana de tolerancia configurada; si excede, el backend rechaza la edición.

---

## ⚙️ Configuración de Tolerancia (ventana de edición)

- Variable: `COTIZACION_EDIT_WINDOW_MINUTES`
- Ubicación: [ERP/settings.py](file:///c:/Users/Jes%C3%BAs%20Ibarra/Desktop/django-backend-v2/ERP/settings.py)
- Default: `30` minutos. Se puede sobreescribir por entorno:

```bash
COTIZACION_EDIT_WINDOW_MINUTES=45
```

---

## ✅ Pruebas Internas (resumen)

- Crear cotización vía onboarding: crea en `cotizaciones` + `cotizacion_detalle` + `cotizacion_detalle_talla`; **no** crea pedido.
- Autorizar: crea `pedido` con folio y duplica el detalle, status `Autorizada (3)`.
- Rechazar: no crea pedido y no gasta folio.
- Solicitar cambios dentro de ventana: al re-enviar onboarding con `cotizacion_id`, cotización pasa a `Cambios Por Autorizar (5)`.
- Aceptar cambios: sincroniza `pedido` con el nuevo detalle; Rechazar cambios: restaura la cotización al `aprobado_snapshot` y no toca `pedido`.

---

## 🧾 Compras - Órdenes de Compra

**Base URL**: `/api/v1/compras/`

### Ver una orden de compra con recepciones relacionadas

- **Endpoint**: `GET /api/v1/compras/ordenes/{id}/`
- **Respuesta**:
  - `detalles` (renglones de la OC) y `recepciones[]` anidadas completas (con su `detalles[]`) se conservan tal cual.
  - **Nuevo** `pedido_vinculado: {id, folio} | null` — el FK `pedido` del modelo permite null.
  - **Nuevo** `documentos[]` — lista plana de documentos ligados a la OC (para FE abrir modal por `tipo + id`). Shape:

    ```ts
    { id: number, tipo: "pedido" | "solicitud_compra" | "recepcion" | "factura_proveedor" | "movimiento_inventario",
      label: string, folio: string, fecha: string | null, estatus: string | number | null }
    ```

    - `movimiento_inventario` se arma via `recepcion_set.movimientoinventario_set` (sin duplicados).

- **Visibilidad de campos $$ (estatus/subtotal/impuestos/gran_total y $ en detalles)**:
  - Se envía todo intacto si `is_superuser` / `is_admin_empresa` o alguno de estos roles: `Mesa-de-Control`, `Ventas`, `Compras`, `Contabilidad`, `ContaVentas`, `ContaCompras`, `MesaControlYVentas`.
  - Cualquier otro rol (incl. WMS sin compras): se eliminan los keys $$ del response.
- Consumo FE: usa optional chaining `oc?.gran_total ?? 0` y `oc?.detalles?.[0]?.precio ?? 0` para no romper.

**Respuesta (resumen de los campos nuevos)**

```json
{
  "id": 112,
  "folio": "OC-000112",
  "estatus": 4,
  "estatus_label": "Parcialmente recibida",
  "pedido_vinculado": { "id": 219, "folio": "PD-000219" },
  "documentos": [
    {
      "id": 219,
      "tipo": "pedido",
      "label": "Pedido",
      "folio": "PD-000219",
      "fecha": "2026-06-12T09:00:00+00:00",
      "estatus": "En produccion"
    },
    {
      "id": 44,
      "tipo": "solicitud_compra",
      "label": "Solicitud de Compra",
      "folio": "44",
      "fecha": null,
      "estatus": null
    },
    {
      "id": 35,
      "tipo": "recepcion",
      "label": "Recepción",
      "folio": "RC-000035",
      "fecha": "2026-07-07T12:00:00Z",
      "estatus": "Recibida"
    },
    {
      "id": 7,
      "tipo": "factura_proveedor",
      "label": "Factura Proveedor",
      "folio": "F-PROV-9021",
      "fecha": "2026-07-08",
      "estatus": "Registrada"
    },
    {
      "id": 5512,
      "tipo": "movimiento_inventario",
      "label": "Movimiento Inventario",
      "folio": "5512",
      "fecha": "2026-07-07T13:10:00Z",
      "estatus": null
    }
  ],
  "detalles": [],
  "recepciones": []
}
```

---

### Editar una orden de compra

- **Endpoint**: `PUT /api/v1/compras/ordenes/{id}/`. No hay `PATCH`.
- **Bloqueada si ya tiene recepciones o está cancelada**: `estatus` = `PARCIALMENTE_RECIBIDA` (4) o `RECIBIDA` (5) → `400`; `CANCELADA` (6) → `400` (`{"estatus": "La orden está cancelada y no puede modificarse."}`). Cualquier otro estatus, incluido `AUTORIZADA` (3), se puede editar.
- Editar **siempre regresa la OC a `POR_AUTORIZAR` (2)**, sin importar de qué estatus venía. Se pierde la autorización → hay que volver a `POST /api/v1/compras/ordenes/{id}/aceptar/`. El `folio` no se toca ni se regenera.
- Body — mismo shape que `POST .../onboarding/`:

  ```json
  { "orden_compra": { "proveedor": 10, "porcentaje_iva": 16, "observaciones": "..." },
    "detalle": [ { "producto": 55, "cantidad": 20, "precio": 120.5 } ] }
  ```

  Si mandas `detalle`, es la lista completa (no es merge parcial): los renglones que no vengan se borran y sus necesidades de compra se liberan igual que al cancelar la OC: vuelven a `pendiente`, sin OC, por lo que aún hace falta (salen otra vez en `necesidades/` y se pueden pedir en otra OC), o quedan `cancelada` si su pre-orden ya se cerró o ya no hace falta nada. Las de los demás renglones no cambian. Desde EC-1155, el renglón que ya estaba **se actualiza en su lugar y conserva su `id`**, y con él sus necesidades de compra, que se marcan recibidas al recibir la OC; antes se borraban y recreaban todos y las necesidades se quedaban «en OC». Se casa por `producto` + `producto_variante`. Si esa pareja se repite en varios renglones, manda el `id` del renglón (opcional; uno que no corresponde se ignora) y, sin él, el orden; al quitar alguno se conservan primero los que tienen necesidades. La respuesta y el `GET` los listan por `id`: los agregados van al final. Si omites `detalle`, los renglones existentes no se tocan.
- También acepta el encabezado **plano** (sin `orden_compra`). Se valida igual que el anidado: un valor inválido (`fecha_vencimiento`, `porcentaje_iva`, ...) → `400` por campo.
- **Cambio de sucursal (EC-1155)**: con necesidades de compra ligadas (sin contar las `cancelada`), la OC solo puede cambiar a la sucursal de esas necesidades; a otra → `400 {"sucursal": "La orden tiene necesidades de compra de la sucursal Matriz y solo puede estar en esa sucursal mientras las tenga ligadas. Para comprar para otra sucursal, cancélala y crea una orden nueva."}`, también en `onboarding/`. Sin necesidades ligadas se sigue permitiendo.
- Respuesta `200`: `{ "orden_compra": {...}, "detalle": [...] }`.
- 404 si la OC no existe o no es de tu empresa (no 403).

### Fecha de generación y fecha de vencimiento (EC-395)

- `fecha_oc` (fecha de generación) **ya no se acepta en el body**, ni en `POST .../onboarding/` ni en `PUT`: el servidor la fija una sola vez al crear la OC con el día local (`timezone.localdate()`, America/Mexico_City) y nunca se vuelve a tocar. Si la mandas en el body, se ignora en silencio (no es error).
- `fecha_vencimiento` sí es editable: agrégala al objeto `orden_compra` del body (`POST .../onboarding/` o `PUT`) como `"fecha_vencimiento": "YYYY-MM-DD"`. El campo ya existía en el modelo pero no estaba expuesto en el onboarding; ahora sí.

### Referencia opcional, varios pedidos y tipo de compra (serie de folio)

Campos nuevos/cambiados en el objeto `orden_compra` de `POST .../onboarding/` y `PUT .../ordenes/{id}/` (todos opcionales; lo que no mandes no se toca, así el flujo actual sigue igual):

| Campo | Tipo | Notas |
|---|---|---|
| `referencia` | string \| null | **Ya no es obligatoria** en el API (nunca lo fue; el "La referencia es requerida" era validación del formulario). `""`/`null` se guardan como `null`. Máx. 50 caracteres (`400` si excede). |
| `pedidos` | `int[]` \| null | Pedidos que surte la OC. Reemplaza la lista completa; `[]`/`null` desvincula. Todos deben ser de la empresa de la OC, si no `400 {"pedidos": ...}`. |
| `pedido` | int \| null | Forma legada de un solo pedido; equivale a `pedidos: [id]`. Si mandas ambos, manda `pedidos`. |
| `tipo_compra` | `"MP"` \| `"PT"` | `MP` = materia prima (default), `PT` = producto terminado. Define la serie del folio al aceptar. Una vez que la OC tiene folio ya no se puede cambiar (`400`). |

Respuesta (`GET` lista/detalle, y `orden_compra` de onboarding/PUT/aceptar) añade:

```json
{ "pedido": 12, "pedido_folio": "PED-000012",
  "pedidos": [12, 15],
  "pedidos_vinculados": [ {"id": 12, "folio": "PED-000012", "estatus": 3, "activo": true, "cliente_nombre": "Cliente SA"},
                          {"id": 15, "folio": "PED-000015", "estatus": 5, "activo": true, "cliente_nombre": "Otro SA"} ],
  "tipo_compra": "PT", "tipo_compra_label": "Producto terminado" }
```

- `pedidos_vinculados[]` trae además `estatus`, `activo` y `cliente_nombre` del pedido (EC-782): la OC avisa si un pedido ligado está cancelado (`estatus` 5) o dado de baja (`activo: false`) sin consultar cada pedido. Salen del mismo prefetch: no agregan consultas.
- `pedido` / `pedido_folio` / `pedido_vinculado` **se conservan** y reflejan el primer pedido de `pedidos` (o `null`): ninguna integración existente se rompe. Una OC creada antes (o desde el admin) con solo `pedido` aparece también en `pedidos`.
- **Folios**: `aceptar` toma la serie activa de la sucursal por `tipo_compra`: `MP` → `SerieFolio.tipo_documento` `ORDEN_COMPRA` u `Orden de Compra` (serie `OC`), `PT` → `ORDEN_COMPRA_PT` u `Orden de Compra PT` (serie `O`). Si no hay serie configurada se usa el folio de respaldo `OC-{empresa}-{id}` / `O-{empresa}-{id}`.
- Rendimiento: crear/editar/aceptar una OC ya no hace consultas por renglón (alta de 10 renglones: 47 → 15 consultas; edición: 62 → 30; aceptar: 16 → 11). Los renglones se insertan en lote conservando su historial.

### Renglones por SKU (OC de PT)

- **OC de PT por SKU**: en una OC de `tipo_compra=PT` cada renglón debe traer `producto_variante`; sin variante es `400` (`detalle`), salvo al editar una OC legada que ya tenía ese mismo producto sin variante (se conserva).
- **Moneda por defecto del proveedor**: `GET /api/v1/compras/ordenes/onboarding/` trae en cada `busqueda.proveedores[]` `moneda_id` y `moneda__codigo_iso` (la moneda dada de alta en el proveedor); el front la preselecciona al elegir proveedor. En el `POST`, si `orden_compra.moneda` no viene, la OC toma la moneda del proveedor y, si no hay proveedor, la moneda base de la empresa. La moneda enviada en el body siempre gana. Al editar (`orden_compra_id`), `moneda: null` conserva la moneda guardada. Si la moneda del proveedor es privada de otra empresa, llega `moneda_id: null` y no se usa como default.
- **Sin empresa** (superusuario incluido): `GET` y `POST /api/v1/compras/ordenes/onboarding/` responden `400 {"empresa": "El usuario no tiene empresa asignada."}` (el `POST`, desde #875); proveedores, productos y variantes siempre son de la empresa del usuario (#862).
- **Búsqueda**: `GET /api/v1/compras/ordenes/onboarding/?tipo_compra=PT` agrega `busqueda.variantes[]` (`id`, `sku`, `producto_id`, `producto_nombre`, `color`, `talla`, `precio_base`): variantes activas de productos activos de tipo Producto Terminado.
  - `limit` y `producto_q` aplican a todas las listas (como antes). Por lista: `proveedor_limit`, `producto_limit`, `variante_limit` (1–1000; `all`/`0`/`-1` = sin tope) y `variante_q` (SKU o nombre, solo variantes; si viene, `producto_q` ya no filtra variantes).
  - Ej. buscar solo SKU: `?tipo_compra=PT&variante_q=10500&variante_limit=20&proveedor_limit=1&producto_limit=1`.
  - Sin `limit` cada lista se topa a 1000. `busqueda` trae `proveedores_truncado`, `productos_truncado` y `variantes_truncado`: `true` = hay más elementos que el tope; en ese caso busca en el servidor con `*_q` en vez de filtrar localmente (#838).
- **Escritura** (`POST .../onboarding/` y `PUT`): renglón con `producto_variante` (el producto sale de la variante). Se valida contra el `tipo_compra` efectivo (body, si no el de la OC):
  - OC de `MP` con `producto_variante` → `400 {"detalle": "El renglón #1 trae SKU: en una OC de materia prima los renglones van por producto."}`, salvo al editar una OC que ya era de `MP` y ya tenía esa variante (EC-1155: el color de la materia prima que traen las OC de `desde-necesidades/`). La excepción no aplica a un SKU de producto terminado: `desde-necesidades/` ya los pone en una OC `PT`; una anterior que nació `MP` se precia mandándola con `tipo_compra: "PT"`. De ese renglón se editan precio y cantidad, no la variante: reenviarlo solo con `producto`, o pasar un renglón a otra variante que ya está en la orden, → `400 {"detalle": "El renglón #1 cambia la variante de un renglón de la orden: en una OC de materia prima solo se editan su precio y cantidad."}`. Quitar o agregar renglones sin variante sigue permitido.
  - Cambiar a `MP` una OC con renglones por SKU sin mandar `detalle` → `400 {"tipo_compra": ...}`.
  - La variante debe ser de las que ofrece la búsqueda (activa, producto activo y de PT) o ya estar en la OC; si no → `400 {"detalle": ...}`.
  - Una OC de `PT` todavía acepta renglones solo con `producto` (pendiente de decisión, #792).
- **Lectura**: cada renglón (`detalles[]` del `GET`, `detalle[]` de onboarding/`PUT`) trae `producto_variante_id`, `producto_variante_sku`, `producto_variante_color`, `producto_variante_talla` (`null` en renglones sin variante). Mismos campos en `busqueda.ordenes_compra[].detalle[]` de `recepciones/onboarding/` y `producto_variante_id`/`producto_variante_sku`/`producto_variante_talla` en `resumen.detalle[]` del encuadre RFID.

### Autorizar una orden de compra (`aceptar/`)

- **Endpoint**: `POST /api/v1/compras/ordenes/{id}/aceptar/`, body opcional `{"proveedor": id}`. Permiso `A-COMPRAS-OC` (`403`). Respuesta `200 {"orden_compra": {...}}` con estatus `AUTORIZADA` (3) y su folio.
- **Requisitos** (#1853; verificación de Compras, 11 dic 2026: OC-00025-2026 se autorizó con precios en $0 y sin almacén). Se validan con la OC bloqueada, **antes de asignar folio**; con el `400` no se escribe nada (ni la OC ni la serie avanzan). En este orden:
  1. Estatus aceptable → `400 {"estatus": "La orden ya no puede aceptarse."}`.
  2. Al menos un renglón → `400 {"detalle": "Agrega al menos un producto antes de aceptar."}`.
  3. Proveedor → `400 {"proveedor": "Proveedor es requerido para aceptar."}`.
  4. Precio mayor a 0 en **todos** los renglones → `400 {"detalle": "Captura el precio (mayor a 0) de todos los productos antes de autorizar: Tela azul, Insumo X."}` (la descripción del renglón o el nombre del producto, hasta 5; `, …` si hay más).
  5. Almacén destino (EC-796) → `400 {"almacen": "Asigna el almacén destino antes de autorizar la orden."}`.
  6. Moneda distinta de MXN sin `tipo_cambio` → `400 {"tipo_cambio": "La orden está en USD: captura el tipo de cambio (pesos por USD)."}`.
  7. Serie de folio activa → `400 {"folio": [...]}` (como antes).
- Una OC creada con `desde-necesidades/` nace en Borrador sin precios ni almacén, y una OC vieja puede no tenerlos: se completan editándola (`PUT` u `onboarding/` con `orden_compra_id`) antes de autorizar. Los renglones con color se reenvían con su `producto_variante` (EC-1155, ver «Renglones por SKU»).
- **`faltantes_autorizar` (#1882)**: lo que `aceptar/` le pediría hoy a la OC, en el orden de la lista anterior: `renglones` (sin renglones), `proveedor`, `precio` (algún renglón en 0), `almacen`, `tipo_cambio`. `[]` = se puede autorizar; `null` = su estatus ya no se autoriza (solo Borrador y Por autorizar). `proveedor` también se puede resolver al autorizar, con `{"proveedor": id}` en el body de `aceptar/`. Sale en el detalle (`GET ordenes/{id}/`, de los renglones ya cargados, sin consultas extra) y en el `orden_compra` de las respuestas de `onboarding/` (alta y edición), `PUT ordenes/{id}/` y `desde-necesidades/` (dos subconsultas en la misma consulta de la OC), y en cada fila de `GET ordenes/` (EC-1142: las mismas dos subconsultas en la consulta de la página, sin consultas por fila; mismo valor que el detalle). Guardar sin ellos sigue permitido; `aceptar/` sigue respondiendo un faltante por intento, el primero de esta lista. `precio` dice que falta, no el importe: sale también sin permiso de importes.
- Consultas: las mismas que antes (16, fijas por renglón): el conteo de renglones reemplaza al `exists()` y la moneda llega con la OC bloqueada.

### Necesidades de compra agrupadas

`GET /api/v1/compras/necesidades/agrupadas/` → las necesidades pendientes de la empresa activa, una fila por material (y variante) y sucursal: `material`, `variante` (el SKU de resurtido o, en materiales de BOM, el color de la materia prima, MP fase 1: con color, `material_codigo` y `material_nombre` son los de la variante, y `existencia` y `en_transito` los de ese color), `sku`, `material_nombre`, `material_codigo` (`cod_proscai` del material y, sin él, `codigo`; ver «Qué código se muestra» en Productos, #1689), `unidad`, `sucursal`, `total_requerido`, `pedidos`, `fecha_mas_urgente`, `existencia`, `en_transito`, `proveedor_habitual` (`{id, nombre}` o `null`), `ultimo_costo` y `ultimo_costo_moneda` (precio y moneda del renglón de la última OC del material, sin convertir, EC-1093), `puede_ver_importes` y `necesidades[]`. Sin empresa → `[]`.

- **Importes (#1849):** `ultimo_costo` es el precio de un renglón de OC, así que sigue la regla de la OC (`puede_ver_contabilidad`, la misma de `ordenes/`). Sin ella, `ultimo_costo` y `ultimo_costo_moneda` llegan `null` y cada fila trae `"puede_ver_importes": false`: úsalo para distinguir "sin permiso" de "sin compras previas" (también `null`). Cantidades, existencias y proveedor no cambian. Una consulta más por petición (los roles del usuario), ninguna por fila; superusuario y admin, ninguna.
- **Material en Calidad (EC-1155):** la recepción marca la necesidad `recibida`, pero la existencia entra al aprobar Calidad. Mientras tanto lo recibido (esperando inspección o en `cuarentena`) cuenta como cubierto: la pre-orden sigue `en_compra` y ni `confirmar-existencias/` ni una edición del BOM lo vuelven a pedir. Al aprobar, la pre-orden pasa a `lista` si ya no falta nada. Lo que Calidad rechaza, y la cuarentena que se devuelve al proveedor, deja de contar como recibido, igual que en el estatus de la OC: la necesidad vuelve a `en_oc` con `cantidad_recibida` = recibido − rechazado, sigue ligada a la OC y se completa con la reposición, sin crear otra necesidad. Si su pre-orden se canceló mientras tanto, pasa a `huerfana`, como las que estaban `en_oc` al cancelarla. Al confirmar existencias, una necesidad `en_oc` cuenta por lo que falta recibir más lo que sigue en Calidad; lo ya aprobado es existencia y no pasa a `sobrante`, así que `cerrar-saldo/` reabre exactamente lo que faltó.

### Crear OC desde necesidades

`POST /api/v1/compras/ordenes/desde-necesidades/` con `{"proveedor": 10, "necesidades": [1, 2]}` → `201`. Necesidades pendientes de **una** sucursal (de varias → `400 {"necesidades": ...}`), un renglón por material y variante, en Borrador y con el proveedor dado.

- **Tipo de compra (EC-1155)**: los SKU de producto terminado (necesidad con variante de un producto de tipo PT) van en una OC `PT`: folio de la serie `O` al autorizar y recepción solo en `ALM-00` (EC-1123). Lo demás va en una `MP`, incluidos los colores de materia prima. No hay que cambiar el tipo después.
- **Lote mixto**: se crean dos OC en la misma transacción, una por tipo, cada una con sus necesidades y sus pedidos.
- **Respuesta**: `{"orden_compra": {...}, "ordenes_compra": [{...}]}`. `ordenes_compra` trae todas las creadas (una, o dos en un lote mixto) y `orden_compra` es la primera (en un lote mixto, la `MP`).
- Con `Idempotency-Key`, el reintento responde las mismas OC en su estado actual; en un lote mixto, si la segunda ya se canceló o eliminó, sale solo la primera. Si se eliminó la primera (#1947), `orden_compra` y `ordenes_compra` traen la que sigue viva; solo con todas eliminadas responde el `409` "ya fue eliminada".

### Cancelar una orden de compra

Cancelar = la orden al proveedor queda anulada **pero se conserva y sigue visible**. Para borrar una OC capturada por error, ver "Eliminar" abajo.

- **Endpoint**: `POST /api/v1/compras/ordenes/{id}/cancelar/`
- **Permiso**: `A-COMPRAS-OC`, igual que `POST .../aceptar/` (los botones «Cancelar» y «Confirmar» del front); sin él → `403` (#1320). Superusuario y admin de empresa pasan. La OC de otra empresa sigue siendo `404`.
- **Body**: `{ "motivo_cancelacion": "El proveedor ya no surte el insumo" }` — requerido; vacío o solo espacios → `400 {"motivo_cancelacion": "El motivo de cancelación es requerido."}`. Se guarda sin espacios al inicio/fin.
- **Solo desde** `BORRADOR` (1), `POR_AUTORIZAR` (2) o `AUTORIZADA` (3). Con `PARCIALMENTE_RECIBIDA` (4), `RECIBIDA` (5) o `CANCELADA` (6) → `400 {"estatus": "La orden ya no puede cancelarse."}` (re-cancelar **no** es idempotente).
- Además revisa los registros reales, no solo el estatus:
  - Recepción activa (`activo = true` y estatus ≠ `CANCELADA`) contra la OC → `400 {"recepciones": ...}`.
  - Factura de proveedor con estatus ≠ `Cancelada` (esté o no dada de baja con `activo = false`) → `400 {"facturas_proveedores": ...}`.
- **Efecto**: `estatus = 6 (CANCELADA)`, guarda `motivo_cancelacion`, `activo` sigue en `true` (la OC sigue en `list` y `retrieve`). Deja un evento en `auditoria_eventos` (`modulo = "compras"`, `accion = "CANCELAR"`, `tabla = "ordenes_compra"`) con quién y cuándo.
- **`CANCELADA` es terminal**: `PUT`, `POST onboarding/` (edición), `POST aceptar/` y la recepción (`POST /recepciones/onboarding/`) la rechazan con `400`, y el onboarding de recepción no la lista.
- **Respuesta `200`**: la OC actualizada con la misma forma que `GET /ordenes/{id}/` (incluye `motivo_cancelacion` y aplica el mismo filtro de campos $$).
- 404 si la OC no existe, está dada de baja o no es de tu empresa.
- `motivo_cancelacion` aparece de solo lectura en `list`/`retrieve` (`null` si nunca se canceló, o si se canceló desde el admin antes de existir esta acción). `PUT` y `onboarding` lo ignoran.

### Eliminar una orden de compra (error de captura)

- **Endpoint**: `DELETE /api/v1/compras/ordenes/{id}/`.
- Es soft delete: pone `activo = false`. **No borra el registro.** No es una cancelación: la OC desaparece de `list` y `retrieve` (ambos filtran `activo=true`). No existe endpoint de "restaurar".
- **Solo desde** `BORRADOR` (1) o `POR_AUTORIZAR` (2) → otro estatus: `400 {"estatus": "Solo se puede eliminar una orden en borrador o pendiente de confirmar."}`. Una OC ya autorizada se anula con `POST .../cancelar/`.
- Además rechaza con `400` si la OC tiene **cualquier** recepción (`{"recepciones": ...}`) o **cualquier** factura de proveedor (`{"facturas_proveedores": ...}`), aun canceladas.
- Deja un evento en `auditoria_eventos` (`modulo = "compras"`, `accion = "DELETE"`).
- Respuesta: `204 No Content`, sin body.
- 404 si la OC no existe o no es de tu empresa.

⚠️ El ViewSet hereda de `ReadOnlyModelViewSet`, pero define su propio `update`/`destroy` → DRF sí enruta `PUT` y `DELETE` igual. No asumas "solo lectura" por el nombre de la clase.

---

## 🧾 Compras - Reintentos seguros (`Idempotency-Key`)

Verificación de Compras (11 dic 2026; #1850): un timeout del front con reintento creaba otro encabezado de OC (1346/1347), otra recepción (RC-00086/RC-00087) u otra factura de proveedor con otra CxP (754/755). Es el mecanismo de finanzas (EC-1031): misma tabla, mismos errores y códigos `X-Error-Code`.

- **Endpoints**: `POST /api/v1/compras/ordenes/onboarding/` (alta y edición), `POST /api/v1/compras/ordenes/desde-necesidades/`, `POST /api/v1/compras/recepciones/onboarding/` y `POST /api/v1/finanzas/facturas-proveedor/`. Publicados en `/api/docs/`.
- **Encabezado** `Idempotency-Key: <UUID>`, opcional. Sin él, todo igual que antes: cada `POST` es un alta.
- **Una clave por intento de captura.** El reintento (timeout, red) manda la **misma clave y el mismo body** (igual valor por valor): responde el documento ya creado, en su estado actual, con el status del alta original (`200` en los `onboarding/`, `201` en `desde-necesidades/` y en la factura), sin otro folio, renglones, movimientos ni CxP.
- **Misma clave con otro body** → `400 {"idempotency_key": ["Esta orden de compra ya se registró con otros datos. Revisa el listado antes de registrar otra."]}` (o «Esta recepción…», «Esta factura…») con `X-Error-Code: idempotency_mismatch`. **Clave que no es UUID** → `400` con `X-Error-Code: idempotency_key_invalid`. **Otra petición con la misma clave sigue en curso** → `409` con `X-Error-Code: operacion_concurrente`: reintentable con la misma clave. **El documento de esa clave se eliminó** (p. ej. `DELETE ordenes/{id}/`) → `409 {"detail": "La orden de compra registrada con este envío ya fue eliminada."}` con `X-Error-Code: idempotency_conflict`: definitivo, no se recrea.
- Un alta rechazada (`400` de validación) no aparta la clave: se revierte con el alta.
- La clave es por empresa activa, usuario y acción: la misma clave en el alta de OC y en la de recepción no choca.
- **El alta de OC va en un solo `POST`** (encabezado y `detalle`, una sola transacción). Mandar el encabezado y luego los renglones en otro `POST` dejaba encabezados sin renglones cuando el segundo fallaba.
- `desde-necesidades/` sin clave ya no duplicaba (la necesidad deja de estar pendiente), pero el reintento respondía `400 {"necesidades": "Solo se consolidan necesidades pendientes."}` sin decir si la primera se aplicó; con la clave responde la OC creada.

### Acciones que no son altas (#1850)

El mismo encabezado, con las mismas reglas y códigos, en acciones cuyo reintento sin clave no duplicaba (bloqueo de fila y validación de estatus) pero respondía un `400` que no dice si la primera petición se aplicó:

| Endpoint | Reintento sin clave | Con la misma clave y el mismo body |
|---|---|---|
| `POST /api/v1/compras/calidad-inspecciones/onboarding/` | `400 {"estatus": "La recepción no está en espera de calidad."}` | `200` con la misma forma del alta (`calidad_inspeccion`, `movimiento_id`, `movimiento_inventario_id`); la inspección en su estado actual (`anulada` si se revirtió) |
| `DELETE /api/v1/compras/ordenes/{id}/` | `404 {"detail": "Orden de compra no encontrada."}` | `204` sin cuerpo, sin otra auditoría |
| `POST /api/v1/ventas/mesa-control/{id}/autorizar/` y `.../cotizaciones/{id}/autorizar/` | `400 {"cotizacion": "La cotización debe estar EN REVISION para ser autorizada."}` | `201 {cotizacion, pedido}` con el pedido ya generado; **una sola clave para las dos rutas**. Si ese pedido ya no está activo → `409 {"detail": "El pedido que generó esta autorización ya fue eliminado."}` (`idempotency_conflict`) |
| `POST /api/v1/wms/pickings/{id}/trasladar/` | `400` (ya está en ese almacén) | `200` con el surtido en su estado actual, sin otra TR |
| `POST /api/v1/wms/despachos/` y `POST /api/v1/wms/despachos/onboarding/` | `400` (las líneas ya se despacharon) | `201` con el despacho en su estado actual (`CANCELADO` incluido), sin otra SALIDA |

- **La clave queda ligada al documento de la URL** en las acciones `{id}/…`: la misma clave sobre otro documento cuenta como otros datos → `400` `idempotency_mismatch`, y no se aplica.
- **Permisos antes que la clave**: sin el permiso de la acción (Mesa de Control, `C-` de recepciones o de OC, `C-WMS-PICKING`, `C-WMS-ENVIO`) responde su `403`/`400` de siempre y no se aparta la clave.
- Un rechazo no aparta la clave, tampoco el `404` que la baja de OC responde sin lanzar: la misma clave sirve para el envío corregido.
- Claves (`ClaveIdempotencia.endpoint`): `compras.calidad.onboarding`, `compras.ordenes.destroy`, `ventas.cotizaciones.autorizar`, `wms.pickings.trasladar` y `wms.despachos`. El alta del surtido conserva `wms.pickings`.

## 🧾 Compras - Ruta Crítica de Orden de Compra

Seguimiento **informativo** de la OC: la fecha en que compras supo que llegó la mercancía y un comentario. No cambia la OC, ni las recepciones, ni inventario, ni WMS (WMS sigue haciendo la recepción real).

- **Endpoint**: `GET|PATCH /api/v1/compras/ordenes/{id}/ruta-critica/` (OC de otra empresa → `404`).
- **GET**: sin captura devuelve los valores por defecto sin escribir; el renglón nace en el primer `PATCH`.
- **PATCH** parcial, body `{"fecha_real_recibo": "2026-10-14", "comentarios": "..."}`. `fecha_real_recibo` es `AAAA-MM-DD` o `null`; `comentarios` máx. 2000 caracteres (vacío = `null`). Fecha inválida → `400`.
- Cada cambio real queda en auditoría (`modulo=compras`, `accion=RUTA_CRITICA`, `id_registro` = id de la OC) con usuario, IP y antes/después; reenviar el mismo valor no audita.
- **Respuesta**: `{"oc_id": 12, "fecha_real_recibo": "2026-10-14", "comentarios": "Llegó completo", "updated_at": "..."}`.

---

## 🧾 Compras - Recepciones (Onboarding)

**Base URL**: `/api/v1/compras/`

⚠️ **La recepción YA NO afecta `Existencia`.** Solo registra el conteo físico y pasa a Calidad. El inventario lo abona `POST /api/v1/compras/calidad-inspecciones/onboarding/` (sección siguiente), únicamente por lo que Calidad aprueba. Si tu frontend asumía que "recepción = ya está en almacén", hay que cambiarlo — ver flujo completo en `DOCS/arquitectura/flujo-recepcion-calidad-compras.md`.

### 1) Obtener datos para el formulario

- **Endpoint**: `GET /api/v1/compras/recepciones/onboarding/`
- **Sin empresa** (superusuario incluido): `400 {"empresa": "El usuario no tiene empresa asignada."}` en `GET` y `POST`, igual que `ordenes/onboarding/` (#862, #875).
- **Query Params (opcionales)**:
  - `orden_compra_id`: si se envía, `busqueda.ordenes_compra[]` trae solo esa orden (si es recibible).
  - `orden_produccion_id` (#1578): si se envía, `busqueda.ordenes_produccion[]` trae solo esa OP (si tiene algo por recibir) y `salidas_maquila[]` solo las suyas.
  - **Una orden por id (#1578)**: con uno solo de los dos, la otra lista viene vacía (con `orden_compra_id`, también `salidas_maquila`) y sin consultarla, para cargar el detalle de la orden elegida sin el de las demás. Con los dos, cada uno acota su lista. Un valor que no es entero mayor a 0 → `400 {"<parámetro>": "..."}`; vacío cuenta como ausente.
  - `tipo_compra`: `MP` (folio OC) o `PT` (folio O, producto terminado). Omitirlo devuelve ambas; otro valor es `400`. En `GET /recepciones/{id}/` no aplica.
  - `q`: busca OC y OP (no SM), antes del tope. Un byte nulo → `400 {"q": ["No se permiten caracteres nulos."]}` (#1577).
  - `almacen_id`: sus ubicaciones. Un valor no numérico o `<= 0` es `400 {"almacen_id": ["Debe ser un id numérico mayor a 0."]}` (EC-987).
  - `vista=lista` (EC-987): las mismas OC y OP, sin `detalle`, y `salidas_maquila: []` sin consultarlas. Sirve para elegir la orden. Nueva Recepción usa la vista completa. Otro valor se ignora.
- **Topes (EC-987)**: hasta 50 OC, 50 OP y 200 SM. `busqueda.ordenes_compra_truncado`, `ordenes_produccion_truncado` y `salidas_maquila_truncado` son `true` si quedaron filas fuera. Con `vista=lista`, el de SM siempre es `false`.
- **Qué OP salen**: las que tienen algo por recibir, directo o con una SM. Se filtran en la consulta, **antes** del tope (EC-987). Las OC no se filtran por pendiente (#1540).
- **Orden de `detalle` (#1828)**: en cada `busqueda.ordenes_produccion[]` y en cada `salidas_maquila[]` de OB/OR, por línea (pedido, producto y color, en el orden en que se capturaron) y, dentro de cada una, tallas de chica a grande (2XCH, XCH, CH, M, G, XG, 2XG…, el orden canónico de EC-1080); sin talla, al final. Antes, por `id`. Solo cambia el orden de la respuesta: lo recibido, lo apartado en maquila y lo pendiente de cada renglón no cambian, y el `POST` identifica el renglón por su `id`. Sin consultas extra.
- **Almacenes (EC-1123)**: cada `catalogos.almacenes[]` trae `id_almacen`, `codigo`, `nombre`, `sucursal_id`, `requiere_ubicacion`, `tipo_almacen` (`MP`, `PT`, `PROCESO`, `CUARENTENA`, `DEVOLUCION`, `TRANSITO`) y `es_producto_terminado` (`true` solo en el `ALM-00` de cada sucursal). Para una OC con `tipo_compra = PT` filtra con `es_producto_terminado`, no con `tipo_almacen`: APARTADOS, EMBARQUE, etc. también son `PT`. Sale de la misma consulta, sin consultas extra.
- **Listado `GET /api/v1/compras/recepciones/`**: cada fila trae el folio del origen, `orden_compra_folio` (`null` si es de OP o si la OC no tiene folio) y `op_folio` (`OrdenProduccion.folio_op`; `null` si es de OC). Ambas llaves vienen siempre (EC-879). Sin consultas extra.
- **Búsqueda, filtros y conteos del listado (EC-1017)**. Solo en el listado (no afectan el detalle), se combinan con los demás y no repiten filas ni alteran `count`. Vacíos cuentan como ausentes; inválidos → `400 {"<parámetro>": ["..."]}`. Sin empresa, lista vacía sin `400` (el superusuario: sin empresa activa nadie más tiene el código de lectura, #1510).
  - `?tipo_origen=OC|OP|SM`: origen de la recepción; `SM` también incluye las de OP recibidas con salida a maquila. Como los demás, solo en el listado: el detalle y `cancelar/` lo ignoran (antes respondían `404` si no coincidía, #1536).
  - `?search=` suma `remision`, `factura_referencia` y el folio de cualquier pedido ligado (los pedidos se buscan solo en la empresa activa, #1536). Con varias palabras, cada una puede coincidir en otro campo o en otro pedido de la misma recepción.
  - `?pedido=<id>` (un id mayor a 0): cualquier pedido ligado, es decir, los de `pedidos` en la fila, no solo el principal (el primero). `?con_pedido=true|false`: con alguno, o "sin pedido" (`pedidos: []`).
  - Pedidos ligados por origen. OC: `pedido` y `pedidos` de la OC. OP (también la OP recibida con SM): `pedido` de la OP y los de `OrdenProduccionPedido`. SM de OB/OR: el pedido de la OB u OR. Python y SQL están juntos en `compras/services/recepcion_pedidos.py`.
  - `?con_proveedor=true|false`: con o sin `proveedor` (las de OP son internas, sin proveedor).
  - `?con_rechazos=true|false`: según `piezas_rechazadas` de la fila (última inspección no anulada). `true`: mayor a 0; `false`: 0 o `null`.
  - `GET recepciones/filtros/`: pedidos ligados y proveedores con al menos una recepción, por folio (los que no tienen, al final) y por nombre: `{"pedidos": [{"id": 13, "folio": "P-00009-2026"}], "proveedores": [{"id": 4, "nombre": "Textiles del Norte"}]}`. 2 consultas.
  - `GET recepciones/resumen/`: `{"generado_en": "...", "pendientes": 42, "completas": 39, "canceladas": 10}`. Pendientes = estatus 1, 3 y 4; completas = 2 y 5; canceladas = 6. Cada número es el `count` del listado con ese `?estatus=`. 1 consulta.
  - `filtros/` y `resumen/` usan el alcance del listado (`activo=true` de la empresa activa, superusuario incluido; vacíos o en 0 sin empresa) e ignoran todos sus parámetros.
- **Detalle `GET /api/v1/compras/recepciones/{id}/`**: cada renglón de `detalles[]` trae `producto_variante_sku` (`null` sin variante) y `producto_variante_talla` (nombre de la talla; `null` sin variante, p. ej. materia prima, o con variante sin talla). La cabecera trae el folio del origen con los mismos nombres que el listado y el encuadre RFID (EC-879): `orden_compra_folio` (`OrdenCompra.folio`) y `op_folio` (`OrdenProduccion.folio_op`). Ambas llaves vienen siempre; la que no corresponde a `tipo_origen` es `null`, y `orden_compra_folio` también puede ser `null` si la OC no tiene folio. No expone los ids `orden_compra`/`op`. Sin consultas extra.
- **Color por renglón (EC-990):** `producto_variante_color` (nombre del color, con las mismas reglas que `producto_variante_talla`) en `GET /compras/recepciones/{id}/` → `detalles[]` y en `GET /compras/ordenes/{id}/` → `recepciones[].detalles[]`. En una muestra (`variante_produccion`), talla y color salen de ella. En los renglones de una SM de OB/OR ambos son `null`: no se toman de la OB/OR. Sin consultas extra; los renglones de SM sin producto tampoco agregan una por renglón.
- **Código del producto** (para materia prima, que no tiene variante): `producto_codigo` (`Producto.codigo`) y `producto_cod_proscai` (código Proscai) en cada renglón de `GET /compras/ordenes/{id}/` → `detalles[]` y `recepciones[].detalles[]`, y de `GET /compras/recepciones/{id}/` → `detalles[]`. `null` si el producto no lo tiene. Sin consultas extra.
- **Mismo renglón repetido en `detalle`** (otra ubicación o lote): se suman las cantidades de la petición por `orden_compra_detalle` / `orden_produccion_detalle` y la suma se compara contra lo pendiente. Si la rebasa → `400 {"detalle": {"<n-1>": {"cantidad_recibida": ["Excede la cantidad pendiente por recibir."]}}}` en el renglón que la rebasa (#1173; forma de #1590, sin repetir el renglón en el texto, #1628).
- **Las O (PT) se reciben igual que las OC**: mismo `POST`, mismo paso por Calidad. Cada orden de `busqueda.ordenes_compra[]` trae `tipo_compra`. En `GET /recepciones/` (y `?tipo_compra=MP|PT`) cada fila trae `orden_compra_tipo_compra` (`null` si es de OP).
- **Respuesta (resumen)**:
  ```json
  {
    "catalogos": {
      "almacenes": [],
      "ubicaciones": [],
      "series_recepcion": [
        {
          "id_serie_folio": 1,
          "tipo_documento": "RECEPCION",
          "serie": "RC",
          "sucursal_id": 2
        }
      ]
    },
    "busqueda": {
      "ordenes_compra": [
        {
          "id": 112,
          "folio": "OC-000112",
          "detalle": [
            {
              "id": 25,
              "producto_id": 1,
              "producto_nombre": "Tela gabardina",
              "cantidad_ordenada": "10.0000",
              "cantidad_recibida": "4.0000",
              "cantidad_pendiente": "6.0000"
            }
          ]
        }
      ],
      "ordenes_compra_truncado": false,
      "ordenes_produccion": [
        {
          "id": 88,
          "folio": "OP-000088",
          "cerrar_orden": true,
          "detalle": [
            {
              "id": 14,
              "producto_id": 9,
              "producto_variante_id": 31,
              "producto_nombre": "Playera Negra M",
              "cantidad_ordenada": "5.00",
              "cantidad_recibida": "2.0000",
              "cantidad_pendiente": "3.0000"
            }
          ]
        }
      ],
      "ordenes_produccion_truncado": false,
      "salidas_maquila": [],
      "salidas_maquila_truncado": false
    }
  }
  ```

### 2) Registrar recepción

- **Endpoint**: `POST /api/v1/compras/recepciones/onboarding/`

**Reglas del flujo**

- La recepción puede ser total o parcial (respecto a lo ordenado en la OC/OP).
- Debe enviarse exactamente un origen: `orden_compra` o `orden_produccion`.
- **Llaves del `400`** (#1640, #1642): un documento de origen que ya no se puede recibir responde con su llave, nunca en `detalle`: `{"orden_compra": ["La orden de compra no tiene productos para recibir."]}`, `{"orden_produccion": ["La orden de producción no tiene productos para recibir."]}` o `{"salida_maquila": ["La SM SM-… no tiene piezas pendientes."]}` (además de `estatus`). `recepcion` siempre es objeto: sin origen o con los dos, `{"recepcion": {"non_field_errors": ["Debes enviar exactamente uno de orden_compra u orden_produccion."]}}`; un campo del encabezado, `{"recepcion": {"<campo>": ["..."]}}`. `detalle` es solo del paso de renglones (sin renglones: `{"detalle": ["La recepción debe tener al menos un renglón con cantidad recibida."]}`).
- La OP cuenta solo sus renglones activos; la OC, todos (sus renglones no tienen baja lógica: al editarla se borran y se vuelven a crear) (#1641).
- **Piezas enteras en la OC (#1880)**: `cantidad_recibida` de un renglón de OC va entera (`3`, `"3.0000"`), la misma regla que la captura del front. La única fracción que pasa es la del renglón que suma exactamente su pendiente (`cantidad_pendiente` de `busqueda.ordenes_compra[].detalle[]`): es lo que mandan "Todo" y "Recibir todo" para cerrar un saldo fraccionario, de una recepción anterior o de un rechazo de Calidad (EC-900). Si no → `400 {"detalle": {"<i>": {"cantidad_recibida": ["Solo se aceptan piezas enteras."]}}}` en el primer renglón fraccionario, sin crear nada ni consumir folio; con un pendiente fraccionario el mensaje agrega «El pendiente fraccionario se recibe completo: 10.5.». Un renglón repetido (otra ubicación o lote) cuenta por su suma. La OP y la SM de OB/OR no cambian (la SM admite 2 decimales, #1308).
- Para `OC`, el backend toma el `producto` desde `OrdenCompraDetalle`.
- Para `OP`, el backend toma `producto` y `producto_variante` desde `OrdenProduccionDetalle`.
- **Almacén que exige ubicación (#1629)**: si el almacén tiene `requiere_ubicacion`, cada renglón de `detalle` lleva `ubicacion`. Si a alguno le falta → `400 {"almacen": ["El almacén exige ubicación en cada renglón."]}` (OC, OP y SM con OP): es regla del almacén, con su llave, y se valida después de las demás reglas del almacén (empresa, sucursal, activo, compras PT), antes de revisar los renglones (un `detalle` con este problema y otro de renglón recibe primero este) y antes de crear nada o consumir folio. Antes llegaba en `detalle.<i>.ubicacion`, solo del primer renglón. Una `ubicacion` de otro almacén sigue siendo error del renglón: `{"detalle": {"<i>": {"ubicacion": ["La ubicación no pertenece al almacén seleccionado."]}}}`. La SM de OB/OR no lleva ubicación y no cambia.
- **Almacén activo**: un almacén `INACTIVO` → `400 {"almacen": ["El almacén está inactivo."]}` (OC, OP y SM con OP), después de validar empresa y sucursal y antes de crear nada o consumir folio. Antes se aceptaba.
- **Compras de producto terminado solo en PRODUCTO TERMINADO (EC-1123)**: una OC con `tipo_compra = PT` solo se recibe en el `ALM-00` de su sucursal (`es_producto_terminado` del `GET`). Si no → `400 {"almacen": ["Las compras de producto terminado solo se reciben en el almacén PRODUCTO TERMINADO."]}`, después de validar empresa y sucursal del almacén y antes de crear nada o consumir folio. Las OC de materia prima (`MP`), las OP y las SM no cambian.
- La recepción genera folio con series como `RC`, `RT` o `RZ`.
- Nace en `estatus = 4 (EN_CALIDAD)` siempre — ya no en `RECIBIDA`/`PARCIAL`. No toca `Existencia`, no genera `MovimientoInventario`, no genera auditoría de inventario (eso se movió a Calidad).
- `OrdenCompra.estatus`/cierre de `OrdenProduccion` (`cerrar_orden`) SÍ se actualizan aquí, basados en el conteo físico — son independientes de que Calidad ya haya liberado o no.

**Body (ejemplo)**

```json
{
  "recepcion": {
    "orden_compra": 112,
    "almacen": 8,
    "serie_codigo": "RC",
    "fecha_recepcion": "2026-06-16T21:16:14.968Z",
    "remision": "R-01",
    "factura_referencia": "F-01",
    "observaciones": "",
    "transportista": null
  },
  "detalle": [
    {
      "orden_compra_detalle": 25,
      "cantidad_recibida": "1"
    },
    {
      "orden_compra_detalle": 26,
      "cantidad_recibida": "1",
      "ubicacion": 12
    }
  ]
}
```

**Body (ejemplo OP)**

```json
{
  "recepcion": {
    "orden_produccion": 88,
    "almacen": 8,
    "serie_codigo": "RC",
    "observaciones": "Entrada de producto terminado desde OP"
  },
  "detalle": [
    {
      "orden_produccion_detalle": 14,
      "cantidad_recibida": "4.0000"
    }
  ]
}
```

**Respuesta (resumen)**

```json
{
  "recepcion": {
    "id": 33,
    "folio": "RC-000033",
    "estatus": 4
  },
  "detalle": [
    {
      "id": 101,
      "recepcion": 33,
      "orden_compra_detalle": 25,
      "orden_produccion_detalle": null,
      "producto": 1,
      "producto_variante": null,
      "ubicacion": null,
      "lote": null,
      "serie": null,
      "cantidad_recibida": "1.0000"
    }
  ]
}
```

Ya NO trae `movimiento_id`/`movimiento_inventario_id` — no hubo movimiento de inventario en este paso.

### 3) Cancelar una recepción registrada por error

`POST /api/v1/compras/recepciones/{id}/cancelar/` con `{"motivo": "Captura duplicada"}` (#1307). Responde `200` con la recepción (forma de `RecepcionSerializer`, `estatus: 6`) más `puede_cancelar: false` (#1541). OP `COMPLETADO` bloquea (`400 {"op"}`), salvo que la OP tenga `cerrar_orden` y ninguna de sus recepciones vivas haya pasado por calidad ni movido inventario (#1326): entonces se cancela y la OP se reabre a `4` Revisión con `fecha_fin = null` (queda en la auditoría como `op_reabierta`). `puede_cancelar` sigue la misma regla.

- **Quién:** admin de la empresa o superusuario; otro usuario, `403`. Una recepción de otra empresa, `404`. Sin `motivo` o con más de 500 caracteres (tras quitar espacios de los extremos), `400 {"motivo"}`.
- **Solo antes de calidad:** `estatus` En calidad (`4`) sin inspección ni movimiento de inventario; la de una SM de OB/OR, que no pasa por calidad, Cerrada (`5`). Ya inspeccionada, de antes del flujo de calidad o ya cancelada: `400 {"estatus"}`.
  - Movimiento de inventario = una ENTRADA de la recepción que sigue en existencia (#1710). No cuentan la de una inspección anulada (`revertir/` ya la sacó), las de delta 0 (cancelar una devolución a proveedor) ni las SALIDAs. Antes, una sola inspección anulada hacía que no contara ninguna entrada de la recepción, también las de otras inspecciones.
- **SM:** su factura de maquila en Borrador se cancela y la SM vuelve a Enviada (`fecha_recepcion` nula): lo recibido con esa recepción vuelve a estar pendiente. Si la recepción tiene otra factura de proveedor sin cancelar (la de maquila ya Registrada, o una de OC), `400 {"facturas_proveedores"}`: se cancela primero en Finanzas.
- **OC:** se recalcula su estatus (Autorizada / Parcialmente recibida / Recibida); después la OC se puede cancelar con `ordenes/{id}/cancelar/`. El `DELETE` de la OC sigue rechazando cualquier recepción, aun cancelada.
- **OP:** si ya está Completada, `400 {"op"}` (también cuando la completó esa misma recepción con `cerrar_orden`, #1326).
- Queda en auditoría (`modulo=compras`, `accion=CANCELAR`, `tabla=recepciones`) con el motivo, y en el historial de la recepción.
- **Datos de la cancelación (EC-926):** se guardan en la recepción `motivo_cancelacion` (completo, hasta 500), `fecha_cancelacion` (ISO 8601) y `cancelado_por` (id del usuario; queda `null` si después se borra al usuario), con `cancelado_por_nombre` (nombre completo o email). Los cuatro vienen en la respuesta de `cancelar/`, en el retrieve y en el listado; `null` si no está cancelada. Las canceladas antes de existir los campos se recuperaron del evento `CANCELAR` de auditoría (un motivo de más de 500 se cortó; el completo sigue en `despues_json`).
- **`puede_cancelar` (en el retrieve `GET recepciones/{id}/` y en la respuesta de `cancelar/`, #1541):** `true` si `cancelar/` procedería para el usuario que consulta, con la misma regla (`compras/services/cancelacion_recepcion.py`): admin/superusuario, empresa activa, estatus y origen, sin inspección ni movimiento, OP no Completada y sin factura de proveedor viva salvo la de maquila en Borrador. No valida el `motivo`. No va en el listado. Sus bloqueos van anotados con `Exists` en la consulta del retrieve: no suma consultas.

---

## 🧾 Compras - Calidad (Onboarding)

**Base URL**: `/api/v1/compras/`

Único punto donde una recepción abona `Existencia`. Filtra entre "ya se contó físicamente" y "ya es stock disponible".

### 1) Obtener recepciones pendientes de inspección

- **Endpoint**: `GET /api/v1/compras/calidad-inspecciones/onboarding/`
- **Permiso (EC-990)**: `R-WMS-RECEPCIONES`. Superusuario y admin de empresa pasan siempre; sin el código → `403`. `C-WMS-RECEPCIONES` no basta para leer.
- **Sin empresa** (superusuario incluido): `400 {"empresa": "El usuario no tiene empresa asignada."}` en `GET` y `POST` (#875), si pasa el permiso.
- Trae las recepciones activas **En calidad** de toda la empresa activa, sin filtrar por sucursal: las 50 más recientes. `inspectores` trae hasta 200.
- **Respuesta (resumen)**:
  ```json
  {
    "empresa_id": 1,
    "recepciones_pendientes": [
      {
        "id": 33,
        "folio": "RC-000033",
        "tipo_origen": "OC",
        "origen_folio": "OC-000120",
        "pedido_id": 45,
        "pedido_folio": "P-00045",
        "pedidos": [{ "id": 45, "folio": "P-00045" }],
        "proveedor_nombre": "Textiles ACME",
        "almacen_id": 8,
        "almacen_nombre": "Almacén general",
        "fecha_recepcion": "2026-09-28T12:00:00Z",
        "detalle": [
          { "id": 101, "producto_id": 1, "variante_produccion_id": null, "producto_nombre": "Tela gabardina", "cantidad_recibida": "1.0000" }
        ]
      }
    ],
    "inspectores": [
      { "id": 5, "numero_empleado": "E-005", "nombre": "Ana", "apellido_paterno": "Ruiz" }
    ]
  }
  ```
  `inspectores` son filas de `hr.Empleado`, **no** usuarios del sistema — ver nota abajo.
- **Origen y pedidos (#1272)**:
  - `origen_folio`: folio de la SM, la OC o la OP, en ese orden. Una OP recibida con SM trae el de la SM. `null` si el documento no tiene folio.
  - `pedidos`: todos los pedidos de la recepción, el principal primero; `[]` si no hay. `pedido_id` y `pedido_folio` son los del principal (`null` sin pedidos).
  - `proveedor_nombre`: `null` si la recepción no tiene proveedor (p. ej. una OP recibida sin SM).
- **Muestras**: el renglón trae `variante_produccion_id` y `producto_id` en `null`; su nombre sale de la variante de producción.

### 2) Registrar la inspección

- **Endpoint**: `POST /api/v1/compras/calidad-inspecciones/onboarding/`
- **Permiso**: `C-WMS-RECEPCIONES`.

**Reglas del flujo**

- `recepcion` debe existir, ser de tu empresa y estar en `estatus = EN_CALIDAD` (4). Cualquier otro estatus → 400.
- **Se inspecciona TODO el detalle de la recepción en un solo POST.** No hay inspección parcial por rondas — si faltó un `recepcion_detalle` o mandaste uno de otra recepción, 400. Una recepción ya inspeccionada no admite un segundo POST.
- Por renglón: `cantidad_aprobada + cantidad_rechazada` debe ser > 0 y **sumar exactamente `cantidad_recibida`** de ese renglón. Más → `400 {"detalle": "El renglón 101 inspecciona más de lo recibido."}`; menos → `400 {"detalle": "El renglón 101 inspecciona menos de lo recibido: aprobada + rechazada deben sumar 3."}` (verificación de Compras, 11 dic 2026: la recepción se cierra con la inspección y lo no inspeccionado no entraba al inventario ni quedaba para devolver). Calidad guarda 2 decimales: con `cantidad_recibida` de más decimales se compara contra lo recibido truncado a 2 (`2.3456` → `2.34`). Nada se escribe con el `400`.
- `resultado` es una etiqueta descriptiva (`cuarentena`, `liberado`, `concesion_cc`, `concesion lazzar` **— así, con espacio, no es typo tuyo**, `rechazo`); no fuerza nada sobre el split de cantidades, ese lo controlas tú con `cantidad_aprobada`/`cantidad_rechazada`. Es obligatorio y no tiene valor por omisión (#1881): el modelo tenía `aprobado`, que no está entre esos valores; la API ya lo exigía, ahora tampoco un alta por ORM o por el admin lo dejan así. Las filas que ya tengan `aprobado` no se tocan.
- Solo `cantidad_aprobada` (la que sea, en cualquier renglón) abona `Existencia` y genera `MovimientoInventario`. `cantidad_rechazada` no entra a almacén. Lo rechazado o en cuarentena (también la `cantidad_rechazada` de un renglón `liberado` o en concesión, p. ej. 5 aprobadas y 1 rechazada del mismo SKU) se puede devolver si la recepción tiene proveedor u OC (ver [Devolución a proveedor](#-compras---devolución-a-proveedor-rechazo--cuarentena-de-calidad)). No hay flujo de scrap.
- **La cuarentena no es un rechazo (EC-1155)**: la `cantidad_rechazada` de un renglón con `resultado: "cuarentena"` sigue pendiente de Calidad, igual que lo que espera inspección. Cuenta como recibida en el estatus, el progreso y el pendiente por recibir de la OC y de la OP, y en las necesidades de compra; no reabre la orden ni se vuelve a pedir, y en el stock digital sale en `en_calidad`. Para resolverla se revierte la inspección (`revertir/`) y se vuelve a inspeccionar: liberada entra al inventario, rechazada vuelve a ser pendiente de la orden. **Devolverla al proveedor también la resuelve**: lo devuelto cuenta como rechazo definitivo (ver [Devolución a proveedor](#-compras---devolución-a-proveedor-rechazo--cuarentena-de-calidad)). Con cualquier otro resultado, `cantidad_rechazada` sí es rechazo. No se factura al proveedor mientras no se apruebe, como hasta ahora.
- Al terminar, la `Recepcion` pasa a `estatus = CERRADA` (5) siempre — sea que se aprobó todo, nada, o mixto.
- `inspector` es un `id` de `hr.Empleado`, **no** el usuario autenticado — `Usuario` y `Empleado` no están ligados en este sistema. El frontend debe traer el selector de inspectores del catálogo de arriba, no asumir el usuario en sesión.
- **Casilla «Auditoría externa»** (`auditoria_externa`, opcional, `false` por omisión): la mercancía la auditó alguien de fuera y se acepta completa.
  - Sin `detalle` (o con `[]`), el backend libera lo recibido de cada renglón: `cantidad_aprobada` = `cantidad_recibida` (truncada a 2 decimales), `cantidad_rechazada` = 0, `resultado` = `liberado`. Todo entra al inventario y la inspección queda `aprobada`.
  - Con `detalle`, cada renglón debe ir `liberado`, sin `cantidad_rechazada` y sumando lo recibido (la regla de siempre). Si no, `400 {"detalle": "Con auditoría externa se acepta toda la mercancía: el renglón 101 debe ir liberado y sin cantidad rechazada. Quita la casilla para rechazar."}` y nada se escribe.
  - `inspector` sigue siendo obligatorio: el empleado que confirma la auditoría.
  - Sin la casilla, todo igual que antes: `detalle` obligatorio (`400 {"detalle": ["Este campo es requerido."]}`).
  - La respuesta, el detalle y el listado traen `auditoria_externa` (`true`/`false`).

**Body (ejemplo)**

```json
{
  "recepcion": 33,
  "inspector": 5,
  "observaciones": "Lote con 1 pieza manchada",
  "detalle": [
    { "recepcion_detalle": 101, "cantidad_aprobada": "0.00", "cantidad_rechazada": "1.00", "resultado": "rechazo", "motivo_rechazo": "mancha de aceite" }
  ]
}
```

Con auditoría externa basta con:

```json
{ "recepcion": 34, "inspector": 5, "auditoria_externa": true }
```

**Respuesta (resumen)**

```json
{
  "calidad_inspeccion": {
    "id": 9,
    "recepcion": 33,
    "recepcion_folio": "RC-000033",
    "tipo_origen": "OC",
    "origen_folio": "OC-000120",
    "proveedor_nombre": "Textiles ACME",
    "almacen_nombre": "Almacén general",
    "recepcion_estatus": 5,
    "orden_compra": 120,
    "pedido_id": 45,
    "pedido_folio": "P-00045",
    "pedidos": [{ "id": 45, "folio": "P-00045" }],
    "inspector": 5,
    "inspector_nombre": "Ana Ruiz",
    "fecha": "2026-09-28",
    "estado": "rechazada",
    "estado_label": "Rechazada",
    "observaciones": "Lote con 1 pieza manchada",
    "auditoria_externa": false,
    "motivo_anulacion": "",
    "fecha_anulacion": null,
    "anulada_por": null,
    "anulada_por_nombre": null,
    "tiene_devolucion_pendiente": true,
    "detalles": [
      {
        "id": 14,
        "recepcion_detalle": 101,
        "producto_nombre": "Tela gabardina",
        "cantidad_inspeccionada": "1.00",
        "cantidad_aprobada": "0.00",
        "cantidad_rechazada": "1.00",
        "resultado": "rechazo",
        "motivo_rechazo": "mancha de aceite"
      }
    ]
  },
  "movimiento_id": null,
  "movimiento_inventario_id": null
}
```

`movimiento_id`/`movimiento_inventario_id` salen `null` cuando nada se aprobó (como en este ejemplo); si algo se aprueba, traen los ids reales igual que antes traía `recepciones/onboarding/`.

### 3) Consultar inspecciones

- **Endpoints**: `GET /api/v1/compras/calidad-inspecciones/` y `GET /api/v1/compras/calidad-inspecciones/{id}/`
- **Permiso (EC-990)**: `R-WMS-RECEPCIONES`. Superusuario y admin de empresa pasan siempre; sin el código → `403 {"detail": "No tienes permiso para consultar esta información."}`.
- **Alcance**: toda la empresa activa (superusuario incluido), sin filtrar por sucursal. Las de otra empresa y las de una **recepción inactiva** no salen en la lista y dan `404` en el detalle y en `revertir/`, como la recepción (EC-990). Sin empresa: lista vacía.
- Misma forma que `calidad_inspeccion` en las respuestas del alta y de `revertir/`. `detalles[]` va ordenado por `id`.
- **Datos de la recepción (EC-990)**, en la lista, el detalle y esas dos respuestas:

  | Campo | Valor |
  |---|---|
  | `tipo_origen` | `OC`, `OP` o `SM` |
  | `origen_folio` | El mismo del onboarding: una OP recibida con SM trae el de la SM. `null` si el documento no tiene folio |
  | `proveedor_nombre` | `Proveedor.nombre`; `null` sin proveedor |
  | `almacen_nombre` | Almacén de la recepción |
  | `recepcion_estatus` | Estatus actual de la recepción, con el mismo nombre que en la respuesta de `revertir/` |
  | `orden_compra` | Id de la OC; `null` si no viene de una |

- **Consultas**: no crecen con las inspecciones ni con los renglones.
- **Paginación**: sin `?limit=` regresa la lista completa; con `?limit=&offset=`, `{count, next, previous, results}` (#1411), hasta 500 por página. Las filas son las mismas.
- **Búsqueda, filtros y orden (EC-1018)**. Aplican con o sin `limit`, pero no en el detalle ni en `revertir/`. Los filtros se combinan (AND). Vacíos cuentan como ausentes, los desconocidos se ignoran e inválidos → `400 {"<parámetro>": "mensaje"}`. Un id inexistente o de otra empresa → `200` sin filas. Sin empresa: todo vacío, sin `400` por los filtros.

  | Parámetro | Valores |
  |---|---|
  | `fecha_desde`, `fecha_hasta` | `YYYY-MM-DD`, inclusivas, sobre `fecha`. Rango invertido → `400 {"fecha_desde": ["..."]}` |
  | `pedido` | Id de cualquier pedido ligado de la empresa (los de `pedidos` en la fila), no solo el principal |
  | `con_pedido` | `true`: con algún pedido ligado de la empresa; `false`: sin ninguno |
  | `tipo_origen` | `OC`, `OP` o `SM`, exacto: el de la fila. **A diferencia de recepciones**, `SM` no incluye las OP recibidas con SM |
  | `proveedor` | Id de un proveedor de la empresa o sin empresa |
  | `inspector` | Id de un empleado (`hr.Empleado`) de la empresa |
  | `con_proveedor` | `true`: con proveedor; `false`: sin proveedor (internas) |
  | `estado` | Resultado de la inspección: `pendiente`, `aprobada`, `rechazada`, `aprobada_condicion` o `anulada`, un solo valor. No es el `resultado` de los renglones |
  | `con_rechazos` | `true`: algún renglón con `cantidad_rechazada` mayor a 0, también en las anuladas y aunque el estado sea `aprobada`; `false`: ninguno |
  | `devolucion_pendiente` | `true\|false`: lo pendiente de devolver (ver la sección siguiente) |

  Los `con_*` también aceptan `1` y `0`. Las fechas solo aceptan `YYYY-MM-DD` exacto (`2026-3-1` → `400`). Un pedido de otra empresa ligado por error no cuenta en `pedido`, `con_pedido`, `search` ni `filtros/`, aunque la fila lo siga mostrando en `pedidos`. Un proveedor o empleado que pasó a otra empresa tampoco se puede filtrar ni sale en `filtros/`.
  - `?search=`: folio de la recepción, OC, OP o SM, nombre o razón social del proveedor, nombre o apellido paterno del inspector, o folio de cualquier pedido ligado de la empresa. Una OP recibida con SM sale por los dos folios. Con varias palabras, cada una puede coincidir en otro campo o en otro pedido; entre comillas se busca la frase completa, también el nombre del inspector (`"Ana Ruiz"`). Un carácter nulo → `400 {"search": ["..."]}`.
  - `?ordering=`: `id`, `fecha`, `estado`, `recepcion__folio` (o `recepcion_folio`), `pedido_folio` (el primer pedido de la fila), `origen_folio`, `proveedor_nombre`, `inspector_nombre`, `piezas_aprobadas` (0 en las anuladas) y `piezas_rechazadas`. Las piezas solo sirven para ordenar: no vienen en la fila. Los nulos van al final y `id` desempata en la dirección del primer campo. Por defecto, o con un campo fuera de la lista, `-fecha,-id`.
- **`GET /api/v1/compras/calidad-inspecciones/filtros/`** (EC-1018): opciones presentes, con los inspectores dados de baja que tienen inspecciones.
  ```json
  {
    "pedidos": [{ "id": 13, "folio": "P-00009-2026" }],
    "tipos_origen": ["OC", "OP"],
    "proveedores": [{ "id": 4, "nombre": "Textiles del Norte" }],
    "estados": ["aprobada", "anulada"],
    "inspectores": [{ "id": 5, "nombre": "Ana Ruiz", "numero_empleado": "E-005" }]
  }
  ```
  Cada lista aplica `search` y todos los filtros **menos el suyo**. `pedido` y `con_pedido` cuentan como uno, igual que `proveedor` y `con_proveedor`. Sin parámetros trae todas las opciones. Pedidos por folio (los que no tienen, al final), proveedores e inspectores por nombre. 5 consultas (6 si `search` trae más de 3 palabras), más la del permiso.
- **`GET /api/v1/compras/calidad-inspecciones/resumen/`** (EC-1018): `{"generado_en": "...", "inspeccionadas": 37}`. Es el `count` del listado con los mismos filtros y `search`, con las anuladas. 1 consulta, más la del permiso.
- `filtros/` y `resumen/` piden `R-WMS-RECEPCIONES`, tienen el alcance del listado y sus mismos `400` en los filtros. Ignoran `limit`, `offset` y `ordering`.

---

## 🧾 Compras - Devolución a proveedor (rechazo / cuarentena de calidad)

Base: `/api/v1/compras/devoluciones-proveedor/`. Permisos: leer `R-WMS-RECEPCIONES`, crear/cancelar `C-WMS-RECEPCIONES` (`403`). Acotado a la empresa del usuario (otra empresa: `404`).

- `GET .../pendientes/?calidad_inspeccion={id}` → renglones `rechazo`/`cuarentena` y los de cualquier otro `resultado` (`liberado`, `concesion_cc`, `concesion lazzar`) con `cantidad_rechazada > 0` (verificación de Compras, 11 dic 2026: un rechazo parcial dentro de un renglón liberado no se podía devolver) `[{calidad_detalle, recepcion_detalle, resultado, producto, producto_nombre, producto_variante_sku, producto_variante_talla, producto_variante_color, cantidad_pendiente}]` (`cantidad_pendiente`: rechazada, o inspeccionada − aprobada, menos lo ya devuelto en devoluciones aplicadas; texto con 4 decimales fijos, como `cantidad` del detalle). SKU/talla/color `null` sin variante (materia prima). Inspección anulada → `[]` y los renglones ya devueltos completos no salen (el POST los rechaza). Inspección de otra empresa o `calidad_inspeccion` no entero → `400 {"calidad_inspeccion"}`.
- **Recepción inactiva (EC-990):** su inspección no se puede devolver. `pendientes/` y el alta responden `400 {"calidad_inspeccion": "Inspección no encontrada."}`, igual que con una de otra empresa. Las devoluciones que ya existían se siguen consultando y cancelando.
- `POST .../` body `{"calidad_inspeccion": id, "motivo": "...", "detalles": [{"calidad_detalle": id, "cantidad": "1"}]}` (`detalles` opcional = todo lo pendiente) → `201` con el documento. Errores `400`: sin `motivo`, inspección anulada, nada pendiente, cantidad no numérica o no finita (`NaN`, `Infinity`), cantidad mayor a la pendiente. El mensaje de `detalles` nombra el renglón por su artículo, p. ej. `"Playera (SKU PL-01, talla M, color Azul): se pueden devolver hasta 0."` (no por su id).
- `POST .../{id}/cancelar/` body `{"motivo"}` → `200`; llena `motivo_cancelacion`, `fecha_cancelacion`, `cancelado_por`. Ya cancelada → `400`.
- **Cuarentena devuelta = rechazo definitivo (EC-1155).** Con la devolución `aplicada`, lo devuelto de un renglón en `cuarentena` deja de contar como recibido, igual que un rechazo; el alta recalcula la orden de la recepción:
  - La OC se reabre para reponerlo (Autorizada si no queda nada recibido, Parcialmente recibida si queda algo) y su necesidad vuelve a `en_oc` con `cantidad_recibida` = lo que queda. `cerrar-saldo/` procede con las reglas de un rechazo si ya no queda nada en cuarentena ni esperando inspección. Una OP Completada vuelve a Revisión.
  - Devolución parcial: solo cuenta lo devuelto; el resto sigue en cuarentena.
  - Al cancelar la devolución, la cantidad vuelve a cuarentena (pendiente de Calidad) y la OC y la necesidad quedan como antes. Una OP que se reabrió no se vuelve a completar sola.
  - Con el saldo de la OC ya cerrado no se cancela una devolución que lleve cuarentena → `400 {"orden_compra": "La OC ya tiene el saldo cerrado: no se puede cancelar la devolución de material en cuarentena."}`: su calidad ya no se puede revertir. Devolver cuarentena de una OC cerrada antes de esta regla no la reabre: lo devuelto vuelve como necesidad Pendiente.
  - Devolver lo que ya era rechazo no cambia la orden ni las necesidades. Los KPIs de rechazos (`resultado = rechazo`) no incluyen la cuarentena devuelta: miden el dictamen de Calidad.
- `GET .../` (filtros `recepcion`, `calidad_inspeccion`, `orden_compra`, `proveedor` —enteros; otro valor → `400`— y `estatus`) y `GET .../{id}/`. Paginación opcional como OC y recepciones (EC-973): sin `?limit=` la lista completa; con `?limit=&offset=` → `{count, next, previous, results}` (`limit` tope 500, inválido → `400`). `?search=` en `folio`, folio de la recepción y de la OC, nombre y razón social del proveedor. `?ordering=` en `id`, `folio`, `fecha`, `estatus`, `total`, `proveedor__nombre` (el de `proveedor_nombre`), `proveedor__razon_social` (el de `proveedor_razon_social`), `recepcion__folio`, `orden_compra__folio` (por defecto `-fecha, -id`).
- Calidad con algo por devolver: `GET /api/v1/compras/calidad-inspecciones/` (lista y detalle) trae `tiene_devolucion_pendiente` (bool, misma regla que `pendientes/`: algún renglón con `cantidad_pendiente > 0`; anulada → `false`) y el listado acepta `?devolucion_pendiente=true|false` (inválido → `400`). Acotado a la empresa activa como el resto del listado.

Campos: `folio` (serie `DEVOLUCION_PROVEEDOR` de la sucursal si existe; si no `DVP-AAMMDDhhmmss…`), `estatus` (`aplicada`/`cancelada`), `proveedor_nombre` (el `nombre` del proveedor, como en la OC, la recepción y la inspección; hasta #1865 era la razón social) y `proveedor_razon_social` (#1865), `motivo`, `fecha`, `usuario`, `total` (cantidad × costo MXN del renglón de la OC), `movimiento_inventario`, `almacen` y `almacen_nombre`, `sucursal_nombre` (como en recepciones; nunca `null`, ambos obligatorios, aunque `almacen_nombre` puede ser `""` porque `Almacen.nombre` tiene `default=''`; en lista y detalle, sin consultas extra, EC-975), `detalles[]` (`producto_nombre`, `producto_variante_sku`, `producto_variante_talla`, `producto_variante_color` —como en `pendientes/`—, `cantidad`, `costo_unitario`, `importe`).

**Importes (#1847):** los de la devolución son los de la OC (el costo de su renglón), así que siguen la regla de la OC (`puede_ver_contabilidad`: superusuario, admin de empresa o un rol activo de departamento Mesa de Control, ventas, compras o contabilidad). Sin ella, lista, detalle, alta y `cancelar/` **omiten** `total` y `costo_unitario`/`importe` de cada `detalles[]` (cantidades, artículo y estatus no cambian) y `?ordering=total`/`-total` se ignora en silencio (queda el orden por defecto, como en la OC). Cada documento trae `"puede_ver_importes": true|false` para distinguir "sin permiso" de "sin importe". Una consulta más por petición (los roles del usuario), ninguna por fila; superusuario y admin, ninguna.

Inventario: lo rechazado nunca entró a `Existencia`, así que la **SALIDA** (y la ENTRADA al cancelar) es de delta 0: queda el movimiento ligado a la recepción, costeado con `inventarios.services.costeo` al promedio vigente, sin descontar stock. Cada alta/cancelación deja un `AuditoriaEvento` (`devoluciones_proveedor`) y entra en la bitácora de documentos (`tipo=devolucion_proveedor`, origen la recepción; el alta ya registra el `total` real).

## 🧾 Compras - Encuadre RFID de Recepción

Conteo RFID previo a la recepción formal (OC u OP).

**0) Candidatos** — `GET /api/v1/compras/recepcion-rfid-encuadres/onboarding/`

Mismo payload y parámetros que `recepciones/onboarding/` (reusa la lógica, no la duplica): `busqueda.ordenes_compra[]`, `busqueda.ordenes_produccion[]` y `catalogos.almacenes[]`. Las OP ya vienen filtradas a las que tienen algo pendiente; las OC no (#1540). Úsalo con **`?vista=lista`** (EC-987) para llenar el formulario de "crear encuadre": no necesita `detalle` ni SM. Solo tiene sentido levantar un encuadre sobre una OC/OP a la que todavía le falta recibir algo.

**1) Crear encuadre** — `POST /api/v1/compras/recepcion-rfid-encuadres/`

```json
{
  "tipo_origen": "OC",
  "orden_compra": 45,
  "almacen": 3,
  "serie_codigo": "RC",
  "remision": "REM-001"
}
```
Manda `orden_compra` **u** `op` (nunca ambos). `empresa`/`sucursal`/`proveedor`/`usuario` los pone el backend. Sin empresa (superusuario incluido) → `400 {"empresa"}`; `almacen` de otra empresa → `400 {"almacen"}` (#875); sin sucursal o de otra sucursal → `400 {"almacen": "Debe pertenecer a la misma sucursal de la orden."}` (antes un almacén sin sucursal pasaba y luego no se podía ligar a la recepción); `INACTIVO` → `400 {"almacen": "El almacén está inactivo."}`. Una OC con `tipo_compra = PT` solo se encuadra en el `ALM-00` de su sucursal, como al recibirla (EC-1123): si no → `400 {"almacen": "Las compras de producto terminado solo se reciben en el almacén PRODUCTO TERMINADO."}`, sin crear el encuadre (antes se creaba y al recibir fallaba con «El encuadre es de otro almacén.»).

**2) Escanear una pieza** — `POST /api/v1/compras/recepcion-rfid-encuadres/{id}/lecturas/`

Manda **exactamente uno** de `epc` o `codigo_tag`; ambos o ninguno → `400 {"epc": "Envía exactamente uno de epc o codigo_tag."}` (el error va en `epc` también si no mandaste ninguno; antes de EC-982 un cuerpo vacío daba `400 {"codigo_tag"}`). Los dos campos tienen tope de 120 caracteres (más largo → `400` en ese campo, antes era `500`). Solo funciona si el encuadre sigue `PENDIENTE` (`400 {"estatus"}`).

```json
{ "epc": "11112222333344445555AAAA" }
```
**Por EPC (recomendado, EC-982).** Una lectura = una pieza. El EPC se normaliza (hex en mayúsculas, sin espacios, `:` ni `-`) y se busca la etiqueta que imprimió el ERP con él **en la empresa del encuadre** (cualquier sucursal); también se reconoce reportado con relleno a 128 bits o sin ceros a la izquierda.
- Etiqueta con variante → producto y variante de la etiqueta, al renglón de esa variante (o, en OC, a un renglón del producto sin variante; si tampoco, sin asignar).
- Etiqueta solo con producto → la regla por producto de siempre (el primer renglón del producto).
- EPC no registrado, o de otra empresa → se guarda **sin asignar** (suma a `total_sin_asignar`) con `metadata.motivo = "epc_no_registrado"`. Etiqueta registrada cuya impresión no tiene producto ni variante → también sin asignar, con `metadata.motivo = "etiqueta_sin_producto"`.
- `codigo_tag` se guarda con el EPC de la etiqueta (o el EPC normalizado si no está registrado); lo que mandó el lector queda en `metadata.epc_leido`. Es repetida (`400 {"epc": "Este tag ya fue leído en este encuadre."}`) si el encuadre ya tiene esa pieza en cualquier forma: con o sin relleno a 128 bits o ceros a la izquierda, leída antes o después de registrar su impresión, o ligada a la misma etiqueta.
- **Una pieza, un encuadre (#1453):** si esa pieza (cualquier forma del EPC o la misma etiqueta) ya está en **otro** encuadre `PENDIENTE` o `ACEPTADO` de la misma OC/OP → `400 {"epc": "Esta pieza ya se leyó en el encuadre N de la misma orden."}`. Las de encuadres cancelados no cuentan. Solo aplica a lecturas por `epc` (un `codigo_tag` de SKU no identifica la pieza).

Respuesta `201` (la lectura): los campos de siempre más `epc` (el EPC, `null` si llegó por `codigo_tag`) y `etiqueta` (id de `EtiquetaRFIDDetalle`, `null` si no está registrado o llegó por `codigo_tag`):
```json
{ "id": 7, "codigo_tag": "11112222333344445555AAAA", "epc": "11112222333344445555AAAA", "etiqueta": 55,
  "orden_compra_detalle": 12, "orden_produccion_detalle": null, "producto": 3, "producto_nombre": "Camisa",
  "producto_variante": 9, "producto_variante_nombre": "Camisa G", "cantidad_leida": "1.0000",
  "metadata": { "resolved": true, "source": "EPC", "epc_leido": "11112222333344445555AAAA" },
  "created_at": "2026-11-26T20:00:00Z" }
```

**Por `codigo_tag` (obsoleto, se retirará).** Para lectores tipo teclado: `{ "codigo_tag": "9999-NEG" }`. Resuelve por `sku` de variante, o `codigo`/`cod_proscai` de producto; el texto se parte por espacios y comas y vale cualquiera de las partes (si varias coinciden, gana la de `id` menor). Con SKU, la lectura va al renglón de esa variante (si la orden no la tiene, a un renglón del producto sin variante; si tampoco, queda sin asignar). Como el repetido se detecta por el texto completo, un SKU solo cuenta una pieza por encuadre. Repetido → `400 {"codigo_tag": "Este tag ya fue leído en este encuadre."}`.

El repetido regresa `400` también si llegan dos envíos simultáneos de la misma pieza (lector que manda doble; antes el segundo podía dar `500`, EC-981).

**2b) Escanear una tanda (EC-998)** — el mismo `POST .../{id}/lecturas/` con `{"epcs": [...]}` (1 a 200 EPC, con el formato de `epc`). Cada EPC se resuelve exactamente como `{"epc"}` (etiqueta de la empresa del encuadre, renglón, sin asignar si no está registrado, `metadata` igual), pero toda la tanda va bajo **un solo** candado del encuadre y uno de la orden, con **8 consultas fijas** sin importar cuántos EPC traiga (una tarima de 500 piezas son 3 peticiones en vez de 500).

```json
{ "epcs": ["11112222333344445555AAAA", "11112222333344445555BBBB", "ABCDEF0123456789ABCDEF01"] }
```
Respuesta `200`:
```json
{
  "creadas": [
    { "id": 8, "codigo_tag": "11112222333344445555AAAA", "epc": "11112222333344445555AAAA",
      "orden_compra_detalle": 12, "orden_produccion_detalle": null, "producto_nombre": "Camisa",
      "producto_variante_nombre": "Camisa G", "metadata": { "resolved": true, "source": "EPC", "epc_leido": "11112222333344445555AAAA" },
      "created_at": "2026-11-27T20:00:00Z" }
  ],
  "rechazadas": [
    { "epc": "11112222333344445555BBBB", "motivo": "en_otro_encuadre",
      "mensaje": "Esta pieza ya se leyó en el encuadre 41 de la misma orden.", "encuadre": 41 },
    { "epc": "ABCDEF0123456789ABCDEF01", "motivo": "repetido_en_encuadre", "mensaje": "Este tag ya fue leído en este encuadre." }
  ]
}
```
- **Se rechaza por pieza y el resto se guarda** (`rechazadas[]`, en el orden en que llegaron; `epc` es el texto tal como se mandó, sin recortar espacios):
  - `repetido_en_tanda`: la misma pieza ya venía antes en la tanda (cualquier forma equivalente del EPC o la misma etiqueta).
  - `repetido_en_encuadre`: el encuadre ya la tiene, con las mismas reglas que el `400` de `{"epc"}`.
  - `en_otro_encuadre`: ya está en otro encuadre `PENDIENTE` o `ACEPTADO` de la misma OC/OP (#1453); trae `encuadre`. Las de encuadres cancelados entran.
  - `mensaje` reutiliza los textos de `{"epc"}`.
- **Se rechaza la tanda completa y no se guarda nada** (`400`): lista vacía (`{"epcs": ["Manda al menos un EPC."]}`), de más de 200 (`{"epcs": ["Máximo 200 EPC por tanda."]}`), algo que no es lista, un EPC vacío, nulo o de más de 120 caracteres (`{"epcs": {"<índice>": ["..."]}}`), mandar además `epc` o `codigo_tag`, o un encuadre que ya no está `PENDIENTE` (`{"estatus": "Solo se puede escanear un encuadre pendiente."}`).
- `creadas[]` es una lectura ligera: los campos de la lectura que usa la pantalla (`id`, `codigo_tag`, `epc`, `orden_compra_detalle`, `orden_produccion_detalle`, `producto_nombre`, `producto_variante_nombre`, `metadata`, `created_at`). La lectura completa sale en `GET .../lecturas/`.
- Reintentar una tanda cuya respuesta se perdió es seguro: lo que ya entró vuelve como `repetido_en_encuadre`.
- `{"epc"}` y `{"codigo_tag"}` siguen exactamente igual (una pieza, `201` o `400`).

**Listado** — `GET /api/v1/compras/recepcion-rfid-encuadres/` (EC-981). Fila ligera: los mismos campos del detalle **sin `lecturas[]` ni `resumen`**, más sus totales planos con los mismos nombres y formato que en `resumen`: `total_esperado`, `total_leido`, `total_sin_asignar` (texto decimal) y `completo` (bool). Para ver las lecturas usa el detalle.

- Paginación opcional, como OC, recepciones y calidad: sin `?limit=` el arreglo completo; con `?limit=&offset=` → `{count, next, previous, results}` (`limit` tope 500; inválido → `400`).
- Filtros (inválidos → `400`): `estatus` (`PENDIENTE`, `ACEPTADO`, `CANCELADO`; uno o varios separados por coma, sin distinguir mayúsculas), `tipo_origen` (`OC`/`OP`), `proveedor`, `almacen`, `sucursal`, `orden_compra`, `op` (ids enteros), `fecha_desde`/`fecha_hasta` (`YYYY-MM-DD`, día local de `fecha_recepcion`), `sin_recepcion` (EC-1026; ver abajo).
- **`?sin_recepcion=`** (EC-1026): `true`/`1` → solo los encuadres sin recepción ligada (`recepcion = null`); `false`/`0` → solo los ligados; vacío u omitido → todos. Otro valor → `400 {"sin_recepcion": ["Debe ser true o false."]}` (lista, como `estatus`; #1627). Se combina con los demás filtros, la búsqueda y la paginación. No filtra por estatus: para ofrecer en "Nueva Recepción" los encuadres que se pueden ligar, usa `?estatus=ACEPTADO&orden_compra=<id>&almacen=<id>&sin_recepcion=true` (u `op=<id>`). El backend no compara el almacén al ligar (#1598): manda `almacen`.
- `?search=` en folio de la OC, `folio_op` de la OP, nombre y razón social del proveedor, `remision` y `factura_referencia`.
- `?ordering=` en `id`, `created_at`, `updated_at`, `fecha_recepcion`, `fecha_aceptacion`, `fecha_cancelacion`, `estatus`, `tipo_origen`, `orden_compra__folio`, `op__folio_op`, `proveedor__nombre`, `almacen__nombre` (NULL al final en ambas direcciones, `id` como desempate). Por defecto `-created_at, -id`.
- Siempre la empresa activa del usuario (superusuario incluido; sin empresa → `[]`): un id o texto de otra empresa no trae filas. Filtros y búsqueda solo aplican al listado, nunca al detalle ni a sus acciones.

**3) Ver detalle + resumen** — `GET /api/v1/compras/recepcion-rfid-encuadres/{id}/`

```json
{
  "id": 1, "estatus": "PENDIENTE", "lecturas": [ { "codigo_tag": "9999-NEG", "cantidad_leida": "1.0000", "producto_nombre": "Tela RFID" } ],
  "resumen": {
    "detalle": [ { "detalle_id": 1, "producto_nombre": "Tela RFID", "ordenado": "100", "ya_recibido": "0", "esperado": "100", "leido": "1.0000", "diferencia": "99.0000" } ],
    "total_esperado": "100", "total_leido": "1.0000", "total_sin_asignar": "0", "completo": false
  }
}
```
- `?sin_lecturas=1` (EC-998): el detalle **sin `lecturas[]`**; el `resumen` es el mismo, calculado con una consulta agrupada por renglón (no trae las lecturas). Sin el parámetro, el detalle no cambia.
- `GET .../{id}/resumen/` (EC-998): solo el `resumen`, con la misma forma, 5 consultas fijas sin importar cuántas lecturas tenga. Para refrescar el avance durante la captura.
- `GET .../{id}/lecturas/` (EC-998): las lecturas del detalle (misma forma que `lecturas[]`), en orden de captura (`id`). Paginación opcional como el listado: sin `?limit=` el arreglo completo; con `?limit=&offset=` → `{count, next, previous, results}` (`limit` inválido → `400`). `limit` mayor a 500 se recorta a 500 sin error: no des la lista por terminada cuando lleguen menos filas que `limit`; sigue `next` hasta `null` (o usa `count`). No acepta `ordering` ni `search` (#1501): el orden es siempre por `id` ascendente.

`esperado` = ordenado − ya recibido (no el total bruto de la OC/OP). `completo` = hay algo esperado y **cada renglón** llegó a su `esperado` con su propio `leido` (#1464): lo leído sin asignar (`total_sin_asignar`) o de más en otro renglón no tapa lo que falta. `total_leido` sigue siendo todo lo que pasó por la antena; lo asignado a renglones es `total_leido − total_sin_asignar`. Mismo valor en listado y detalle. `completo` es solo informativo; el backend no bloquea aceptar un encuadre incompleto.

**4) Aceptar** — `POST /api/v1/compras/recepcion-rfid-encuadres/{id}/aceptar/` (sin body). Pasa a `ACEPTADO`. **No mueve inventario ni crea `Recepcion`** — solo deja el conteo validado; la recepción formal se sigue haciendo con `recepciones/onboarding/` de siempre.

`aceptar/` y `cancelar/` responden **solo la cabecera** del encuadre (EC-998): los campos del detalle sin `lecturas[]` ni `resumen` (`estatus`, `estatus_label`, `aceptado_por*`, `fecha_aceptacion`, `motivo_cancelacion`, `fecha_cancelacion`, `cancelado_por*`, `updated_at` y el resto). Con 500 lecturas la respuesta bajaba ~222 KB.

---

## 🔒 Compras - Controles (permisos, reversa de calidad, cerrar saldo, encuadre)

### Permisos que ahora valida el servidor

Superuser y admin de empresa pasan siempre. Sin el permiso → `403 {"detail": "No tienes permiso para esta acción (CLAVE)."}`, salvo en las filas que indican otro mensaje.

| Acción | Permiso |
|---|---|
| Crear OC: `POST ordenes/onboarding/` y `POST ordenes/desde-necesidades/` | `C-COMPRAS-OC` |
| Editar OC: `PUT/PATCH ordenes/{id}/` | `E-COMPRAS-OC` |
| Eliminar OC: `DELETE ordenes/{id}/` | `D-COMPRAS-OC` |
| Aceptar, cancelar y cerrar saldo de OC | `A-COMPRAS-OC` (sin cambio en aceptar y cancelar) |
| Liberar calidad: `POST calidad-inspecciones/onboarding/` (es lo que mete la mercancía al inventario) | `C-WMS-RECEPCIONES` |
| Calidad: `GET calidad-inspecciones/onboarding/` (EC-990) | `R-WMS-RECEPCIONES` |
| Calidad: listado y detalle de inspecciones (EC-990), `filtros/` y `resumen/` (EC-1018) | `R-WMS-RECEPCIONES`; `403 {"detail": "No tienes permiso para consultar esta información."}` |
| Encuadre RFID: crear, `lecturas/`, `aceptar/`, `cancelar/` | `C-WMS-RECEPCIONES` |
| Encuadre RFID: listado, detalle, `onboarding/` (`GET`, #1439), `resumen/` y `GET lecturas/` (EC-998) | `R-WMS-RECEPCIONES` |
| Recepciones: listado, `filtros/`, `resumen/` y `kpis/` (#1510) | `R-WMS-RECEPCIONES` o `R-COMPRAS-RECEP`; `403 {"detail": "No tienes permiso para consultar esta información."}` |
| Recepciones: detalle `GET recepciones/{id}/` (#1510) | Los del listado o el de cualquier pantalla que lo abre: `R-COMPRAS-OC` (OC), `R-PRODUCCION-OP` (OP y salidas a maquila), `R-PRODUCCION-OB`, `R-PRODUCCION-OR`, los del detalle del pedido (`R-CRM-PEDIDOS`, `R-WMS-PEDIDOS`, `R-COMPRAS-PEDIDOS`, `R-MESACONTROL-PEDIDOS`, `R-PRODUCCION-CM`, `R-WMS-PICKING`, `R-WMS-PACKING`, `R-WMS-ENVIO`) y los de la bitácora (`R-CORE`, `R-CORE-REPORTES`); mismo `403` |

Los demás `GET` no cambian. Recepciones (#1510): antes bastaba la sesión; los códigos son los de las rutas del frontend que las leen (`nucleo.permisos.CODIGOS_RECEPCIONES` y `CODIGOS_RECEPCION_DETALLE`). El código de módulo (`R-WMS`, `R-COMPRAS`) no abre la sección. Sin empresa activa no hay códigos (son por empresa): `403`; el superusuario sin empresa ve la lista vacía. Para quien no es admin cuesta una consulta fija por petición (resolver sus códigos), no por fila. `onboarding/` conserva su regla (#1295) y `cancelar/` la suya.

### Revertir una calidad liberada por error — `POST /api/v1/compras/calidad-inspecciones/{id}/revertir/`

- Solo admin de empresa o superuser (`403` si no). Body `{"motivo": "Liberada por error"}`, obligatorio (`400 {"motivo": ...}`).
- Saca del almacén lo que entró con esa inspección: una **SALIDA** ligada a la recepción, al mismo costo con que entró. Aparece en el kardex y en `reporte-movimientos-periodo` / `reporte-existencias-periodo` (`accion="SALIDA"`, `despues_json.reversa_calidad=true`).
- La inspección queda `estado="anulada"` (`estado_label: "Anulada"`) con `motivo_anulacion`, `fecha_anulacion`, `anulada_por` y `anulada_por_nombre` (#1373). Sus cantidades dejan de contar en lo recibido y lo rechazado de la OC/OP.
- La recepción vuelve a **En calidad** (`estatus: 4`): reaparece en `calidad-inspecciones/onboarding/` para inspeccionarla de nuevo, o se cancela con `recepciones/{id}/cancelar/` (ahora sí procede, y `puede_cancelar` vuelve a `true`). El estatus de la OC/OP se recalcula.
- `404` si la recepción está inactiva (EC-990; antes `400`).
- `400` si:
  - ya está anulada;
  - la recepción no está cerrada por calidad;
  - la OC tiene el saldo cerrado;
  - la OP está Completada;
  - hay una factura de proveedor sin cancelar;
  - la inspección tiene devoluciones a proveedor aplicadas → `400 {"devoluciones_proveedor"}`: cancélalas primero (#1372; si no, lo rechazado se reclamaría dos veces tras reinspeccionar);
  - **ya no hay existencia suficiente** (se surtió o se consumió). En ese caso se corrige con un ajuste de inventario.
- Tras la SALIDA se recalculan las pre-órdenes **Listas** de la sucursal, igual que tras consumir una OP (#1375): la que se quede sin material regresa a Faltan materiales / En compra con `regreso_motivo` "Se revirtió la calidad de la recepción RC-…".
- `200 {"calidad_inspeccion": {...}, "recepcion_estatus": 4, "orden_compra_estatus", "movimiento_id", "movimiento_inventario_id"}`.
- Auditoría: `AuditoriaEvento` `compras/REVERTIR` (tabla `calidad_inspecciones`) y `inventarios/SALIDA` (tabla `existencias`).

### Cerrar saldo de una OC — `POST /api/v1/compras/ordenes/{id}/cerrar-saldo/`

Para cuando el proveedor surtió parcial y ya no mandará el resto.

- Requiere `A-COMPRAS-OC`. Body `{"motivo": "Proveedor ya no surte"}`, obligatorio.
- Con material en cuarentena → `400 {"recepciones": "La OC tiene material en cuarentena, todavía pendiente de Calidad: revierte la inspección para liberarlo o rechazarlo, o devuélvelo al proveedor, antes de cerrar el saldo."}`: cerrada, ya no se podría revertir su calidad. La cuarentena ya devuelta no lo impide: cuenta como rechazo.
- Aplica a una OC **Parcialmente recibida** (`estatus: 4`), o **Autorizada** (`3`) porque Calidad rechazó todo lo que recibió, o se devolvió desde cuarentena (EC-1155: tiene alguna recepción no cancelada y ningún renglón conserva algo recibido); en los dos casos, sin recepciones esperando calidad. Si no → `400`; una Autorizada sin recepciones se cancela, no se cierra. La recepción, el rechazo y las devoluciones a proveedor no se tocan.
- La OC pasa a **Recibida** (`estatus: 5`) con `saldo_cerrado: true`, `motivo_cierre`, `fecha_cierre`, `cerrada_por` y `cerrada_por_nombre` (#1373) (en el detalle, el listado y el historial de OC del proveedor; de solo lectura). El detalle de la pre-orden (`GET /api/v1/produccion/pre-ordenes/{id}/`) también trae `saldo_cerrado` en cada `ordenes_compra[]` (#1376). No se reabre, y su calidad ya no se puede revertir.
- Necesidades de pre-orden en la OC: cada una se queda con lo que sí llegó (Recibida). **Lo que faltaba vuelve a ser una necesidad Pendiente sin OC**, para comprarlo en otra OC, siempre que su pre-orden siga abierta. Un material del BOM, solo por lo que la pre-orden todavía necesita comprar (#1953): si ya se cubrió por otra vía (la pre-orden está Lista) no nace ninguna. La compra directa de un SKU de resurtido vuelve siempre completa. Después se recalculan las pre-órdenes.
- Responde `200` con la OC (forma del retrieve). Auditoría `compras/CERRAR_SALDO`.

### Encuadre RFID: cancelar y auditoría

- `POST /api/v1/compras/recepcion-rfid-encuadres/{id}/cancelar/` con `{"motivo": "Escaneo duplicado"}` (obligatorio). Aplica a un encuadre Pendiente, o Aceptado que aún no generó recepción. `400` si ya está cancelado o ya tiene recepción (en ese caso se cancela la recepción). No mueve inventario.
- **Ligar el encuadre a la recepción (#1441):** `POST /api/v1/compras/recepciones/onboarding/` acepta `recepcion.encuadre_rfid` (opcional). Debe ser de la empresa, estar `ACEPTADO`, sin recepción, de la misma OC/OP y **del mismo almacén** que la recepción (#1598: `400 {"encuadre_rfid": ["El encuadre es de otro almacén."]}`); si no → `400 {"encuadre_rfid"}`, sin crear la recepción ni consumir folio. Con una SM de bordado o reflejante (sin OP) no aplica: `400 {"encuadre_rfid"}` (#1599; antes se ignoraba). `GET /recepciones/{id}/` trae `encuadre_rfid`: el id del encuadre con el que se recibió, o `null` (#1600; en la misma consulta del detalle). Queda `encuadre.recepcion` = la nueva recepción, y desde ahí `cancelar/` del encuadre responde `400 {"recepcion"}`. Al cancelar la recepción, el encuadre se libera (`recepcion = null`, en la auditoría `encuadres_rfid_liberados`).
- Campos nuevos (solo lectura): `aceptado_por`, `aceptado_por_nombre`, `fecha_aceptacion`, `motivo_cancelacion`, `fecha_cancelacion`, `cancelado_por`, `cancelado_por_nombre` (#1373), y `usuario_nombre` junto a `usuario` (quien creó el encuadre: nombre o correo; en detalle, listado, create, `aceptar/` y `cancelar/`, sin consultas extra, #1440).
- `recepcion_folio` (texto) y `recepcion_estatus` (entero de la recepción: `1` Borrador, `2` Recibida, `3` Parcial, `4` En calidad, `5` Cerrada, `6` Cancelada) junto a `recepcion` (id), EC-1026: la recepción ligada, `null` los tres si no está ligado. En listado, detalle (también con `?sin_lecturas=1`), create, `aceptar/` y `cancelar/`, sin consultas extra. Como cancelar la recepción libera el encuadre, en la práctica nunca sale `6`.
- `aceptar/` y `cancelar/` dejan `AuditoriaEvento` (`compras/ACEPTAR`, `compras/CANCELAR`, tabla `recepcion_rfid_encuadre`).
- Concurrencia (EC-981): `aceptar/`, `cancelar/` y `lecturas/` bloquean la fila del encuadre y deciden con su estatus ya bloqueado. Un `cancelar/` que se confirma mientras otro usuario acepta hace que ese `aceptar/` responda `400 {"estatus"}` (antes quedaba `ACEPTADO` conservando los datos de la cancelación), y no entra una lectura a un encuadre que se acaba de aceptar o cancelar. `cancelar/` responde y audita el estado real de la fila (p. ej. `aceptado_por` si se aceptó en medio).

### Rastreo en auditoría (bitácora)

Todo se ve en `GET /api/v1/auditoria/documentos/?tipo=...&documento_id=...` y en `.../linea-tiempo/`:

| Qué pasó | `tipo` | Renglón de la bitácora |
|---|---|---|
| Revertir calidad | `calidad_inspeccion` (nuevo) | `Aprobada → Anulada` |
| | `recepcion` | `Cerrada → En calidad` |
| | `movimiento_inventario` | la `Salida` de la reversa, colgada de la recepción |
| Cerrar saldo | `orden_compra` | un solo renglón (#1371): `Parcialmente recibida → Saldo cerrado` (`estatus_codigo: "SALDO_CERRADO"`) |
| Encuadre | `encuadre_rfid` (nuevo) | `Pendiente → Aceptado` y `→ Cancelado` |

`folio` (#1374): la inspección lleva el de su recepción y el encuadre el de su OC (u OP); ninguno tiene folio propio.

**`total` (#1848):** en `documentos/` y en `linea-tiempo/` cada fila muestra su `total` solo si el usuario puede ver los importes de ese tipo de documento con la regla de su módulo; si no, `null` (el renglón sale igual). Pedido: la de pedidos (contabilidad de ventas o de compras, EC-784). `orden_compra` y `devolucion_proveedor`: la de la OC (`puede_ver_contabilidad`). `salida_maquila`: `R-PRODUCCION-COSTOS`, como `salidas-maquila/`. `factura`: `R-CONTABILIDAD` o `R-CONTABILIDAD-FACTURACION`; `cobro`: `R-CONTABILIDAD` o `R-CONTABILIDAD-CXC`; `factura_proveedor`, `pago`, `nota_credito` y `movimiento_bancario`: `R-CONTABILIDAD` (la lectura de su sección en Finanzas, como en la vista 360 del pedido, #1243). Superusuario y admin de empresa ven todos. Antes la regla de pedidos valía para todos los tipos: un rol de ventas veía el `total` de salidas a maquila y de documentos de Finanzas. Cada regla se evalúa una vez por petición y solo si la página trae ese tipo: sin consultas por fila.

La línea de tiempo de la OC o de la recepción ya incluye la inspección, sus movimientos (entrada y salida de la reversa) y los cambios de estatus. El motivo completo, quién y cuándo están en el documento (`motivo_anulacion`/`anulada_por`, `motivo_cierre`/`cerrada_por`, `motivo_cancelacion`/`cancelado_por`) y en `AuditoriaEvento`.

## 🧾 Compras - KPIs por pantalla (EC-432 / EC-434 / EC-436)

Cada uno es la tarjeta de KPIs de **una pantalla específica**. `GET /compras/dashboard/` (el resumen general) se retiró en EC-784: responde `404`; el dashboard de Compras se sirve desde `ordenes/kpis/` (EC-782). Mismo patrón en los 3: `GET`, todo agregado en DB, cada bloque trae `"disponible": true/false` — cuando es `false` viene con `"motivo"` y el frontend debe mostrarlo como "próximamente", nunca calcularlo ni ocultarlo.

**Reglas comunes**
- **Parámetros no soportados → `400`** (`{"parametros": ["..."]}`), nunca se ignoran en silencio. `ordenes/kpis/` no acepta ninguno; `recepciones/kpis/` y `proveedores/kpis/` aceptan los de su sección. Los filtros aplicados se devuelven en `filtros`.
- **Nunca se suman monedas ni unidades de medida distintas**: los montos vienen por moneda (cada fila con monto trae `moneda`) y las cantidades por unidad. Con más de una unidad, `cantidad_*`/`pct` agregados vienen `null` y `mezcla_unidades: true`; usar `por_unidad`. `unidad: null` = productos sin unidad capturada.
- **Drill-down acotado**: máximo 20 filas, con `drill_down_total` y `drill_down_truncado`.
- **Criterios compartidos** entre `recepciones/kpis/` y `proveedores/kpis/` (`compras/services/kpi_criterios.py`): OC *comprometida* = activa en Autorizada/Parcial/Recibida; *recibido neto* = recibido en recepciones de OC − rechazado por Calidad (igual que el estatus de la OC); *rechazo* = renglón de Calidad con `resultado = rechazo` en una recepción de **OC** (las de producción no cuentan); *diferencia de precio* = facturas `Registrada` y activas, solo si factura y OC están en la misma moneda.
- **Superusuario**: acotado a su empresa, igual que cualquier usuario y que el listado de OC (#834). Sin empresa (superusuario incluido) recibe `disponible: false` + `motivo`. El listado y el detalle de proveedores y recepciones siguen la misma regla: sin empresa, `[]` y `404`.
- **Permiso de contabilidad** (mismo criterio que el listado de OC, `puede_ver_contabilidad`): sin permiso, `ordenes/kpis/` omite los `monto` y `gasto_por_categoria` llega como `{"disponible": false, "motivo": "Sin permiso de contabilidad."}`; `recepciones/kpis/` hace lo mismo con `diferencia_precio` y omite `valor_rechazado`, `por_moneda` y `valor_linea` de `material_rechazado`. Conteos y cantidades no cambian. `proveedores/kpis/` omite `costo_facturado` y `costo_pactado_oc` de `diferencia_precio.por_moneda[]` (el `pct` se queda) y `kpis-detalle/?factor=precio` omite `precio_facturado` y `precio_pactado` (#859). Los 3 KPIs y `kpis-detalle/` traen `"puede_ver_importes": true|false` con ese mismo criterio: úsalo para decidir si mostrar montos, no el texto de `motivo` (#841, #860). Sin empresa, los 3 KPIs responden 200 con `false`; `kpis-detalle/` responde 404, porque el usuario no tiene ningún proveedor accesible (#876).

### Órdenes de Compra — `GET /api/v1/compras/ordenes/kpis/`

```json
{
  "generado_en": "2026-10-08T12:00:00Z",
  "ocs_abiertas": {
    "disponible": true, "total": 12,
    "por_moneda": [{ "moneda": "MXN", "total": 11, "monto": "90000.00" }, { "moneda": "USD", "total": 1, "monto": "94838.16" }],
    "por_estatus": [{ "estatus": 3, "estatus_label": "Autorizada", "moneda": "MXN", "total": 8, "monto": "120000.00" }]
  },
  "ocs_vencidas_sin_recibir": { "disponible": true, "total": 3, "drill_down": [{ "oc_id": 88, "folio": "OC-000088", "fecha_entrega_estimada": "2026-10-01", "dias_vencida": 7 }] },
  "ciclo_compra": { "disponible": false, "motivo": "El flujo Requisición → Solicitud de compra no se usa hoy; no hay fecha de requisición." },
  "gasto_por_categoria": { "disponible": true, "categorias": [{ "categoria": "Tela", "moneda": "MXN", "monto": "80000.00" }, { "categoria": "Sin categoría", "moneda": "MXN", "monto": "5000.00" }] }
}
```
`gasto_por_categoria` agrupa por `Producto.categoria_producto.nombre` y moneda de la OC (una fila por categoría y moneda), y solo cuenta OCs comprometidas (Autorizada/Parcial/Recibida).

**Dashboard de Compras (EC-782)** — claves nuevas en la misma respuesta (las anteriores no cambian; sigue sin aceptar parámetros). Todas sobre las OC activas (`activo=true`) de la empresa:

```json
{
  "ocs_por_grupo": { "disponible": true, "activas": 42, "por_autorizar": 8, "autorizadas_o_completadas": 34, "en_curso": 7, "recibidas": 20, "canceladas": 43 },
  "valor_ocs_activas": { "disponible": true, "total": 42, "por_moneda": [{ "moneda": "MXN", "total": 40, "monto": 345611.5 }] },
  "top_ocs_por_moneda": { "disponible": true, "monedas": [{ "moneda": "MXN", "ocs": [{ "id": 128, "folio": "OC-1-128", "gran_total": 40702.0, "moneda_codigo": "MXN", "proveedor_nombre": "Telas Norte" }] }] },
  "ocs_en_curso_proxima_entrega": { "disponible": true, "drill_down": [{ "id": 115, "folio": "OC-1-115", "proveedor_nombre": "Telas Norte", "fecha_entrega_estimada": "2026-11-10" }], "drill_down_total": 7, "drill_down_truncado": false }
}
```

- `ocs_por_grupo`: `activas` = estatus ≠ 6; `por_autorizar` = 1 y 2; `autorizadas_o_completadas` = 3, 4 y 5; `en_curso` = 4; `recibidas` = 5; `canceladas` = 6.
- `valor_ocs_activas`: Σ `gran_total` de las activas por moneda (`monto`).
- `top_ocs_por_moneda`: las 5 activas de mayor `gran_total` **dentro de cada moneda** (desempate por id descendente).
- `ocs_en_curso_proxima_entrega`: las 8 OC en estatus 4 con la `fecha_entrega_estimada` más próxima; sin fecha, al final. `drill_down_total` (= `ocs_por_grupo.en_curso`) y `drill_down_truncado` como en los demás drill-downs.
- Sin permiso de importes (`puede_ver_importes: false`): `valor_ocs_activas.por_moneda[]` sin `monto` (los conteos quedan) y `top_ocs_por_moneda` = `{"disponible": false, "motivo": "Sin permiso de contabilidad."}` (el ranking mismo delataría cuáles OC valen más). Sin empresa: las 4 claves con `disponible: false` y `motivo`.
- El valor es `gran_total` (con IVA), igual que `ocs_abiertas`: el dashboard deja de sumar `total`.

### Recepciones — `GET /api/v1/compras/recepciones/kpis/`

Parámetros opcionales (se aplican sobre la OC): `sucursal`, `proveedor` (ids), `fecha_desde`, `fecha_hasta` (`YYYY-MM-DD`, sobre `fecha_oc`).

```json
{
  "generado_en": "2026-10-08T12:00:00Z",
  "filtros": { "sucursal": null, "proveedor": null, "fecha_desde": null, "fecha_hasta": null },
  "cumplimiento_cantidad": {
    "disponible": true, "mezcla_unidades": false, "cantidad_ordenada": 500, "cantidad_recibida": 430, "pct": 86.0,
    "por_unidad": [{ "unidad_id": 1, "unidad": "MTR", "cantidad_ordenada": 500, "cantidad_recibida": 430, "pct": 86.0 }],
    "drill_down": [{ "oc_id": 12, "folio": "OC-000012", "unidad_id": 1, "unidad": "MTR", "cantidad_ordenada": 50, "cantidad_recibida": 20, "pct": 40.0 }],
    "drill_down_total": 1, "drill_down_truncado": false
  },
  "recepciones_parciales": { "disponible": true, "ocs_parciales": 4, "ocs_recibidas_o_parciales": 15, "pct": 26.7 },
  "diferencia_precio": {
    "disponible": true, "lineas_evaluadas": 14, "lineas_moneda_distinta": 0,
    "por_moneda": [{ "moneda": "MXN", "lineas_evaluadas": 14, "costo_facturado": "52000.00", "costo_pactado_oc": "50000.00", "diferencia": "2000.00", "pct": 4.0 }],
    "drill_down": [{ "id": 3, "factura_id": 9, "factura_folio": "FP-9", "producto": "Tela Azul", "moneda": "MXN", "precio_facturado": "6.00", "precio_pactado": "5.00", "diferencia_linea": "6.00" }],
    "drill_down_total": 1, "drill_down_truncado": false
  },
  "material_rechazado": {
    "disponible": true, "mezcla_unidades": false, "cantidad_rechazada": "12.00",
    "por_unidad": [{ "unidad_id": 1, "unidad": "MTR", "cantidad_rechazada": "12.00" }],
    "por_moneda": [{ "moneda": "MXN", "valor_rechazado": "1800.00" }],
    "drill_down": [{ "id": 5, "recepcion_id": 5, "recepcion_folio": "RC-000005", "producto": "Tela Azul", "unidad": "MTR", "moneda": "MXN", "cantidad_rechazada": "5.00", "valor_linea": "750.00", "motivo_rechazo": "Fuera de tono" }],
    "drill_down_total": 1, "drill_down_truncado": false
  }
}
```
Montos y cantidades son **números JSON** (no strings) en este endpoint. `lineas_evaluadas: 0` = no hubo líneas que evaluar (distinto de diferencia 0). `material_rechazado` se valoriza al precio pactado en la OC. `cumplimiento_cantidad.drill_down` lista OC y unidad con algo pendiente (recibido neto < ordenado), peor cobertura primero.

### Proveedores — `GET /api/v1/terceros/proveedores/kpis/`

Shape distinto: es una **lista de proveedores** (scorecard), no un solo agregado — ordenada de mejor a peor por `scorecard.puntaje` (desempate por nombre e id). Solo proveedores activos.

Parámetros opcionales: `proveedor`, `sucursal`, `fecha_desde`, `fecha_hasta` (como en recepciones), `meta_scorecard` (0-100, default 80, para el semáforo) y `limite` (1-200, default 50). Sin empresa → `disponible: false` + `motivo` (distinto de "sin datos", que es `proveedores: []`).

```json
{
  "generado_en": "2026-10-08T12:00:00Z",
  "disponible": true,
  "filtros": { "sucursal": null, "proveedor": null, "fecha_desde": null, "fecha_hasta": null, "meta_scorecard": 80.0, "limite": 50 },
  "total_proveedores": 1, "truncado": false,
  "proveedores": [
    {
      "proveedor_id": 7, "proveedor_nombre": "Textiles ACME",
      "entrega_a_tiempo": { "pct": 92.0, "recepciones_a_tiempo": 23, "recepciones_total": 25, "recepciones_con_compromiso": 25 },
      "calidad": { "pct_rechazado": 2.1, "cantidad_rechazada": "8.00", "cantidad_inspeccionada": "380.00" },
      "lead_time": { "dias_promedio_real": 11.2, "dias_promedio_pactado": 10.0, "recepciones_medidas": 25 },
      "cumplimiento_cantidad": { "pct": 97.5, "mezcla_unidades": false, "cantidad_ordenada": "400.00", "cantidad_recibida": "390.00", "por_unidad": [] },
      "diferencia_precio": { "pct": 1.5, "por_moneda": [{ "moneda": "MXN", "costo_facturado": "10150.00", "costo_pactado_oc": "10000.00", "pct": 1.5 }] },
      "scorecard": { "puntaje": 96.5, "semaforo": "verde" }
    }
  ]
}
```

- `entrega_a_tiempo.pct` = a tiempo / `recepciones_con_compromiso`: una recepción cuya OC no tiene `fecha_entrega_estimada` no cuenta como tarde; sin ninguna con fecha, `pct` es `null` y no entra al `scorecard`. Las fechas se comparan en hora de Ciudad de México.
- `lead_time`: real (recepción − fecha de la OC) y pactado (fecha prometida − fecha de la OC) se promedian sobre las **mismas** recepciones, las que tienen ambas fechas (`recepciones_medidas`); sin fecha prometida ambos son `null`.
- `cumplimiento_cantidad` y `diferencia_precio`: con más de una unidad o moneda el `pct` es `null` (no se mezclan) y el factor no entra al `scorecard`; el detalle va en `por_unidad`/`por_moneda`.
- `scorecard.puntaje` es el **promedio simple** de los 4 factores (entrega a tiempo, 100-%rechazo, cumplimiento, 100-|%diferencia precio|), sin pesos configurables — si a un proveedor le falta un factor se promedia solo entre los que sí tiene. Semáforo: verde ≥ `meta_scorecard`, amarillo ≥ meta−10, rojo debajo.
- **Registros detrás de cada fila**: `GET /api/v1/terceros/proveedores/{id}/kpis-detalle/?factor=puntualidad|calidad|cumplimiento|precio` (+ `sucursal`, `fecha_desde`, `fecha_hasta`) devuelve `{ total, truncado, tope: 100, registros: [...] }` con los mismos criterios.

---

## 💰 Finanzas y Contabilidad (Módulo Completo)

**Base URL**: `/api/v1/finanzas/`

### Integración rápida para Next.js

La forma más simple de integrar este módulo es pensar en 4 flujos:

1. **Ventas / Cobranza**
   - `pedido -> factura -> cuenta_por_cobrar -> cobro -> movimiento_bancario -> conciliacion`
2. **Compras / Pago a proveedor**
   - `orden_compra / recepcion -> factura_proveedor -> cuenta_por_pagar -> pago -> movimiento_bancario -> conciliacion`
3. **Catálogos contables**
   - `clientes-contabilidad`, `bancos`, `cuentas-bancarias`, `cuentas-contables`, `centros-costo`
4. **Seguimiento**
   - `notas-credito`, `alertas-mora`, `dashboard`, `polizas`

### Reglas que simplifican la integración

1. **Usuario normal**: no mandes `empresa` en el body. El backend la toma del usuario.
2. **Superusuario / Admin Empresa**: manda siempre `empresa` en `POST` y `PUT`, excepto en acciones que solo piden ids concretos.
3. **Usa ids directos**. No intentes reconstruir relaciones en frontend.
4. **Cobros** usan `cobro_detalles[].cxc` e `importe_aplicado`.
5. **Pagos** usan `pago_detalles[].cxp` e `importe_aplicado`.
6. **Conciliación preparar** solo recibe `cuenta_bancaria`, `fecha_inicio`, `fecha_final`, `saldo_estado_cuenta`.
7. **Movimientos bancarios generados por cobros/pagos no se editan**. Se cancelan desde el origen o con su acción de cancelar.
8. **Líneas hijas solo en `POST`.** `poliza_detalles`, `cobro_detalles`, `pago_detalles`, `nota_credito_detalles`, `factura_proveedor_detalles`: van anidadas al crear el padre. En `PATCH`/`PUT` se ignoran (sin edición de renglones todavía). Para corregir, cancela y crea de nuevo.
9. **Alcance por sucursal (#753).** Facturas, notas de crédito, CxC, cobros y alertas de mora de CxC se filtran por las sucursales del usuario (`sucursales` + `sucursal_default`). Admin de empresa y superusuario ven toda la empresa. Lo de otra sucursal no aparece en listas ni en la búsqueda, el detalle da `404` y usarlo al crear da `400`. Un cobro con líneas de otra sucursal no aparece. Pólizas, bancos, CxP, conciliaciones y reportes siguen por empresa. Regla en `finanzas/scope.py`.
10. **Paginación opcional de los listados (EC-1025).** `clientes-contabilidad`, `cuentas-por-cobrar`, `facturas`, `polizas`, `facturas-proveedor`, `cuentas-por-pagar`, `cobros`, `pagos`, `movimientos-bancarios`, `conciliaciones-bancarias` y `notas-credito` aceptan `?limit=&offset=`. Sin `limit` responden el arreglo de siempre (mismas filas, mismo orden, mismos campos); con él, `{count, next, previous, results}` con los mismos filtros y orden (`limit` tope 500; `limit` u `offset` inválidos → `400`). Se combina con `?ligero=true` de pólizas y facturas de proveedor. `?ordering=` desempata por `id`, para que las páginas no repitan ni pierdan filas. Las acciones (`facturas/onboarding/`, `cobros/resumen/`, `dashboard/`…) y `alertas-mora/` no paginan.
11. **Facturas eliminadas fuera del listado (#1664).** `GET /facturas/` (y `GET /facturas/onboarding/` sin `?pedido=`) y `GET /facturas-proveedor/` ya no traen las eliminadas (`activo: false`, un Borrador dado de baja). `?activo=false` trae solo las eliminadas y `?activo=true` solo las vigentes. Vacío no filtra y otro valor responde `400`. El detalle y el desglose de una eliminada siguen respondiendo.

### Mapa de trazabilidad por id

#### Flujo venta -> cobranza

| Paso | Tabla / recurso         | Id que liga                                        |
| ---- | ----------------------- | -------------------------------------------------- |
| 1    | `facturas`              | `pedido_id`, `cliente_id`, `id`                    |
| 2    | `cuentas_por_cobrar`    | `factura_id`, `cliente_id`, `id`                   |
| 3    | `cobros`                | `cliente_id`, `cuenta_bancaria_id`, `id`           |
| 4    | `cobro_detalle`         | `cobro_id`, `cxc`                                  |
| 5    | `movimientos_bancarios` | `cobro_id`, `cuenta_bancaria_id`, `id`             |
| 6    | `conciliacion_detalle`  | `conciliacion_id`, `movimiento_bancario_id`        |
| 7    | `poliza_detalle`        | `factura_id`, `cobro_id`, `movimiento_bancario_id` |

#### Flujo compra -> pago

| Paso | Tabla / recurso         | Id que liga                                                 |
| ---- | ----------------------- | ----------------------------------------------------------- |
| 1    | `facturas_proveedor`    | `oc_id`, `recepcion_id`, `proveedor_id`, `id`               |
| 2    | `cuentas_por_pagar`     | `factura_proveedor_id`, `proveedor_id`, `id`                |
| 3    | `pagos`                 | `proveedor_id`, `cuenta_bancaria_id`, `id`                  |
| 4    | `pago_detalle`          | `pago_id`, `cxp`                                            |
| 5    | `movimientos_bancarios` | `pago_id`, `cuenta_bancaria_id`, `id`                       |
| 6    | `conciliacion_detalle`  | `conciliacion_id`, `movimiento_bancario_id`                 |
| 7    | `poliza_detalle`        | `factura_proveedor_id`, `pago_id`, `movimiento_bancario_id` |

#### Flujo bancos / contabilidad

| Recurso             | Ids clave                                                                                                                                                 |
| ------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `bancos`            | `id`, `empresa_id`                                                                                                                                        |
| `cuentas_bancarias` | `id`, `banco_id`, `moneda_id`, `empresa_id`                                                                                                               |
| `cuentas_contables` | `id`, `empresa_id`, `cuenta_padre_id`                                                                                                                     |
| `centros_costo`     | `id`, `empresa_id`                                                                                                                                        |
| `polizas`           | `id`, `empresa_id`, `sucursal_id`, `centro_costo_id`                                                                                                      |
| `poliza_detalle`    | `id`, `poliza_id`, `cuenta_contable_id`, `centro_costo_id` y vínculos opcionales a `factura`, `factura_proveedor`, `pago`, `cobro`, `movimiento_bancario` |

### Factura Proveedor: adjuntar PDF y fusión OC + RC + factura (EC-397)

`FacturaProveedor` ya trae `oc` y `recepcion` como FK, así que es el ancla natural para los 3 documentos.

- **`POST /api/v1/finanzas/facturas-proveedor/{id}/adjuntar-pdf/`** — `multipart/form-data` con campo `archivo` (el PDF de la factura del proveedor). Valida que empiece con `%PDF` y pese ≤ 10 MB; si no, `400`. Se guarda como bytes en la propia fila (`pdf_adjunto`/`pdf_adjunto_nombre`), sin storage externo. Respuesta `200`: `{ "tiene_pdf_adjunto": true, "pdf_adjunto_nombre": "factura.pdf" }`.
- **`GET /api/v1/finanzas/facturas-proveedor/{id}/pdf-fusionado/`** — genera un PDF simple de la OC (datos + renglones) y otro de la Recepción, y los junta con el PDF adjunto en un solo archivo (`application/pdf`, `Content-Disposition: inline`), en ese orden: OC → RC → factura. `400` si todavía no se adjuntó el PDF de la factura.
  Factura de maquila (sin OC): la primera página es la SM (folio, origen, maquilero, líneas) y el archivo se llama `SM-RC-Factura-…pdf` (#1233).
- **`POST /api/v1/finanzas/facturas-proveedor/{id}/ajustar-maquila/`** — factura de maquila de una SM en Borrador (#1242). Nace con una línea por renglón de la SM (lo recibido × precio de maquila, sin impuestos). Body `{"lineas": [{"id", "precio_unitario"?, "descuento"?, "impuesto"?}]}`; no agrega ni quita líneas y recalcula el encabezado. Responde la factura como el `retrieve`. `400` si no es de maquila o no está en Borrador. Las facturas exponen `salida_maquila_folio` y `oc_folio` siempre viene (`null` sin OC); `?salida_maquila=<id>` filtra.
- **Tope por lo recibido, folio y moneda de `facturas-proveedor`** (verificación de Compras, 11 dic 2026: se facturaron 20 piezas de una recepción de 15 ya facturada, un folio repetido en la misma recepción y una factura MXN de una OC en USD). En el alta, por renglón con `recepcion_detalle`:
  - `cantidad` mayor a 0 y no más de lo recibido menos lo ya facturado en facturas **vivas** de esa partida (activas y no canceladas: el Borrador cuenta, la cancelada libera); dos renglones de la misma partida en la misma factura se suman. El `400` va por índice: `{"factura_proveedor_detalles": {"1": {"cantidad": ["Solo quedan 4 por facturar (recibido 10, ya facturado 6)."]}}}`; también `"No puede exceder lo recibido (10)."`, `"La cantidad debe ser mayor a 0."` y `"Solo quedan 4 por facturar (recibido 10, ya facturado 0, en otros renglones de esta factura 6)."`.
  - `folio`: no se repite (sin distinguir mayúsculas) entre las facturas vivas de la misma recepción → `400 {"folio": ["La recepción ya tiene una factura vigente con el folio F-1."]}`, en el alta y al editar el folio o la recepción. El mismo folio en otra recepción se acepta.
  - `proveedor` y `moneda` deben ser los de la OC → `400 {"proveedor": ["Debe ser el proveedor de la orden de compra."]}` / `{"moneda": ["Debe ser la moneda de la orden de compra."]}`. Al editar se valida solo el que cambia (o los dos si cambia la OC).
  - Concurrencia: el alta bloquea la recepción, así que dos altas simultáneas sobre la misma partida no la facturan dos veces (la segunda responde el `400` del tope). Reintentos: `Idempotency-Key` (ver «Compras - Reintentos seguros»).
- **Tipo de cambio de `facturas-proveedor` (#1854)**: la factura guarda su `tipo_cambio`, pesos por unidad de su `moneda` (decimal mayor a 0, hasta 6 decimales; `0`, negativo, más decimales o texto → `400 {"tipo_cambio": [...]}`). Se resuelve en el alta y, al editar, solo si cambia `moneda`, `fecha_emision` o `tipo_cambio` (`null` pide resolverlo otra vez):
  1. el que manda el body (el `TipoCambio` del CFDI del proveedor cuenta como enviado);
  2. si no viene y la factura está en USD, el oficial del DOF del día anterior a `fecha_emision` (Banxico, la misma regla de la factura de venta; sin `BANXICO_TOKEN` no hay);
  3. si tampoco, el de su OC, cuando está en la misma moneda;
  4. en moneda extranjera sin ninguno → `400 {"tipo_cambio": ["La factura está en USD: captura su tipo de cambio (pesos por USD)."]}` y no se guarda nada.

  En MXN no se guarda (`null`, vale 1), como en la factura de venta; la de maquila nace en MXN. Con CxP viva queda fijo, como el total, el proveedor y la moneda: cambiarlo → `400 {"tipo_cambio": ["No se puede modificar el tipo de cambio de una factura de proveedor que ya tiene cuenta por pagar."]}`, y cambiar `fecha_emision` no lo recalcula. Lo traen `list`, `retrieve`, `?ligero=1` y las respuestas de escritura, sin consultas extra. Las facturas anteriores quedan en `null` (no se rellenan).
- **Montos de `facturas-proveedor` (#385)**: el `POST` exige **al menos una línea** en `factura_proveedor_detalles` (`400` si no) y los montos del encabezado (`subtotal`, `descuento`, `impuestos`, `total`) se **derivan de las líneas**: si el body los manda y no cuadran → `400`. Por línea, `subtotal` y `total` que no se manden se calculan (`cantidad × precio_unitario` y `subtotal − descuento + impuesto`); un `total` de línea que no cuadra → `400`. En `PUT`/`PATCH` los montos no se editan (las líneas tampoco) y una factura sin líneas no se puede registrar. El admin aplica lo mismo (mínimo una línea; montos de solo lectura, recalculados al guardar). Las facturas viejas sin líneas no se migran.
- `list`/`retrieve` de `facturas-proveedor` exponen `tiene_pdf_adjunto` (bool); **no** devuelven el binario (`pdf_adjunto` se excluye del serializer a propósito).
- Deliberadamente simple: nada de storage en disco ni de servicios externos (Vercel serverless tiene filesystem efímero, y esto se va a Oracle OCI pronto) — el PDF vive como bytes en Postgres igual en cualquier infraestructura.

### Permisos de finanzas (#856, EC-711)

Aplica a todo `/api/v1/finanzas/` salvo Facturama (`facturama/...`) y el webhook de Syncfy:

- **Leer** (`GET`, y los `POST` que solo calculan, como `polizas/{id}/validar-cuadre/`) es **jerárquico** (EC-746), igual que en el frontend: `R-CONTABILIDAD` (código de módulo) lee todo Finanzas; un código de sección lee sólo los endpoints de su sección. Sin ninguno de los dos → `403 {"detail": "Usted no tiene permiso para realizar esta acción."}`.

  | Endpoints (lectura) | Se leen con |
  |---|---|
  | `facturas/` (listado, detalle, `desglose/`, `cfdi/`, `onboarding/` GET) | `R-CONTABILIDAD` o `R-CONTABILIDAD-FACTURACION` |
  | `facturas/{id}/previsualizar-poliza/` | sólo `R-CONTABILIDAD` (es un asiento contable; pendiente de decidir si la sección de facturación lo abre) |
  | `cuentas-por-cobrar/` (listado y detalle) | `R-CONTABILIDAD` o `R-CONTABILIDAD-CXC` |
  | `cobros/` (listado, detalle, `rep/`, `resumen/`) | `R-CONTABILIDAD` o `R-CONTABILIDAD-CXC` (CxC y Cobros son una sola sección) |
  | `clientes-contabilidad/` (listado y detalle) | `R-CONTABILIDAD` o `R-CONTABILIDAD-CLIENTES` |
  | Todo lo demás: `cuentas-bancarias/`, `bancos/`, `notas-credito/`, `cuentas-por-pagar/`, `facturas-proveedor/`, `pagos/`, `polizas/`, `movimientos-bancarios/`, `conciliaciones-bancarias/`, `alertas-mora/`, `dashboard/`, `reportes-contables/`, catálogos contables, etc. | sólo `R-CONTABILIDAD` |

  Los códigos de sección no se heredan entre sí: `R-CONTABILIDAD-CXC` no lee facturas ni `R-CONTABILIDAD-FACTURACION` lee cobros. Lo que una sección necesita de otra va embebido en su propia respuesta (ver los campos del cobro abajo) o el frontend lo deshabilita con su motivo.

  **Excepción aceptada:** `GET facturas/{id}/desglose/` se lee con `R-CONTABILIDAD-FACTURACION` aunque embebe `cobranza` (la CxC de la factura: estatus, total, saldo, fechas) y `notas_credito` (folio, estatus, motivo, fecha de emisión, total). Es el seguimiento de la propia factura, no la sección de CxC.

  **Pólizas del detalle de CxC:** `GET cuentas-por-cobrar/{id}/` se lee con `R-CONTABILIDAD-CXC`, pero su campo `polizas` (asientos con cuentas contables, centros de costo, cargos y abonos) es de Contabilidad: sin `R-CONTABILIDAD` llega como `[]`. Superusuario y admin de empresa lo reciben siempre. Un `[]` significa entonces "sin pólizas" **o** "sin permiso para verlas"; quien lo muestre debe distinguirlo por el permiso del usuario. La `factura` embebida sí viene completa con la sección (seguimiento de la propia CxC, mismo criterio que `desglose`).
- **Escribir** (`POST`, `PUT`, `PATCH`, `DELETE` y acciones como `cancelar/`, `generar/`, `desde-pedido/`, `onboarding/` POST, `adjuntar-pdf/`, `syncfy/sessions/`) exige `E-FIN-FACTURAS`. Sin él → `403 {"detail": "No tienes permiso para modificar datos de finanzas."}` (cobros, pólizas, conciliaciones y notas de crédito conservan su mensaje propio). Se revisa antes de validar el body: el `403` no trae datos ni errores de campo.
- Superusuario y admin de empresa pasan siempre. Otra empresa sigue siendo `404`.
- La regla de lectura no cambia el alcance de filas: empresa siempre y, en facturas, CxC y cobros, sucursal para quien no es admin (#753).

#### Campos de cuenta bancaria en el cobro (EC-746)

`GET cobros/` y `GET cobros/{id}/` traen, además de `cuenta_bancaria` (id) y `cuenta_bancaria_alias`, dos campos de solo lectura para quien sólo tiene `R-CONTABILIDAD-CXC` y no puede leer `cuentas-bancarias/`:

- `cuenta_bancaria_moneda_codigo` (string, p. ej. `"MXN"`): código ISO de la moneda de la cuenta (la misma fuente que `moneda_codigo` de `cuentas-bancarias/`). `null` si la moneda no tiene código ISO (nunca `""`); la cuenta y su moneda son obligatorias, así que no hay otro caso de `null`. Esas monedas tampoco salen en `cobros/resumen/`.
- `cuenta_bancaria_activo` (bool): si la cuenta sigue activa.

No agregan consultas: el listado une cliente, cuenta y moneda y trae las líneas en bloque (2 consultas en total, antes 3 por fila).

#### Resumen de cobros por moneda — `GET /api/v1/finanzas/cobros/resumen/` (EC-746)

Los cobros aplicados del periodo, agrupados por el código de la moneda de la cuenta bancaria, legibles con `R-CONTABILIDAD-CXC`.

- **Parámetros**: `fecha_inicio` / `fecha_fin` (solo `AAAA-MM-DD`; alias `fecha_desde` / `fecha_hasta`, que solo se leen si el nombre principal va vacío o con solo espacios). Por omisión, del día 1 del mes en curso a hoy, igual que el dashboard. Fecha mal formada → `400 {"<parámetro>": ["Usa el formato AAAA-MM-DD."]}`, con la clave `fecha_inicio` / `fecha_fin` aunque llegue por su alias; `fecha_inicio` posterior a `fecha_fin` → `400 {"fecha_fin": ["No puede ser anterior a fecha_inicio."]}` (mismo mensaje que `reportes-contables/`). Sin `fecha_fin`, un `fecha_inicio` futuro también es rango invertido.
- **Mismas reglas en `dashboard/`** (EC-849): sus fechas se validan igual (alias, valores por omisión y los mismos `400`), y `moneda_id` (alias `moneda`) que no es un entero no negativo → `400 {"moneda_id": ["Debe ser un entero válido."]}`. Antes esos casos daban `500` y el rango invertido `200`. En ambos endpoints los parámetros se validan antes de mirar la empresa, así que los `400` aplican también sin empresa.
- **Empresa** (EC-849): siempre la empresa activa del usuario, superusuario incluido. `empresa_id` / `empresa` ya no se leen (se ignoran, sin `400`): aquí, en `dashboard/`, en `reportes-contables/` y en `POST alertas-mora/generar/` (ni en el body ni en el query). Sin empresa activa, `cobros/resumen/` responde `200` con `por_moneda: []` y `dashboard/` `200` con su forma de siempre en cero (`cantidad`/`total_documentos` en `0`, montos en `"0.00"`, `top_clientes`, `top_proveedores`, `cuentas` y `saldos_por_moneda` vacíos, `por_dia: {}`, `alertas_mora` en `0`); antes el dashboard daba `403`. `reportes-contables/` y `alertas-mora/generar/` siguen respondiendo `403` sin empresa.
- **CxC del `dashboard/` (EC-1025)**: el bloque `cuentas_por_cobrar` (totales, vencidas, por vencer y `top_clientes`) cuenta las CxC con la regla del listado `cuentas-por-cobrar/`: una CxC es de su `empresa`; sólo la antigua sin `empresa` cuenta por la de su factura. Antes también sumaba la CxC de otra empresa cuya factura era de la activa (y su cliente salía en `top_clientes`).
- **Respuesta**:

```json
{
  "periodo": {"fecha_inicio": "2026-11-01", "fecha_fin": "2026-11-03"},
  "por_moneda": [
    {"moneda_id": null, "moneda_codigo": "MXN", "cantidad": 3, "monto_total": "60.00"},
    {"moneda_id": 7, "moneda_codigo": "USD", "cantidad": 0, "monto_total": "0.00"}
  ]
}
```

- `por_moneda`: una entrada por cada **código** (`codigo_iso` tal como está guardado, sin normalizar mayúsculas ni espacios; los vacíos se excluyen) de las monedas de las cuentas bancarias de la empresa (activas o no), ordenadas por `moneda_codigo`, **incluidos los que no tienen cobros** (`cantidad: 0`, `monto_total: "0.00"`). Varias filas de `Moneda` con el mismo código (p. ej. la MXN global y una MXN privada de la empresa) dan una sola entrada con los cobros sumados. Lista vacía si la empresa no tiene cuentas. Sólo se exponen id y código de la moneda, ningún otro dato bancario.
- `moneda_id` es **nullable**: el id cuando una sola `Moneda` respalda la entrada, `null` cuando son varias con ese código. La clave estable de cada entrada es `moneda_codigo`.
- Por código: cobros `Aplicado` con `fecha_cobro` dentro del periodo y cuenta en una moneda con ese código; `cantidad` es el número y `monto_total` la suma de `total_cobrado` con 2 decimales, en string.
- **Alcance**: el del listado de cobros (activos, empresa y, para quien no es admin, sucursal #753), sin sus filtros de query (`cliente`, `estatus`, etc.). Para quien ve toda la empresa, cada entrada es la SUMA de `cobros_periodo` del dashboard con `?moneda_id=` sobre cada moneda de ese código (el dashboard filtra por id, no por código).
- Dos consultas como máximo (monedas y agregado), sin importar cuántos cobros haya.

### Catálogo oficial de endpoints

| Pantalla Next.js         | Endpoint principal                                    | Acciones útiles                                                                                           | Ids clave                                                   |
| ------------------------ | ----------------------------------------------------- | --------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------- |
| Clientes contabilidad    | `GET /api/v1/finanzas/clientes-contabilidad/`         | solo lectura                                                                                              | `id`                                                        |
| Facturas clientes        | `GET/POST /api/v1/finanzas/facturas/`                 | `POST /facturas/onboarding/`, `POST /facturas/desde-pedido/`, `POST /facturas/registrar-pendiente-cobro/` | `id`, `pedido`, `cliente`                                   |
| Cuentas por cobrar       | `GET /api/v1/finanzas/cuentas-por-cobrar/`       | detalle `GET /{id}/` trae factura y pólizas relacionadas                                                  | `id`, `factura_id`, `cliente`                               |
| Cobros                   | `GET/POST /api/v1/finanzas/cobros/`                   | `POST /cobros/{id}/cancelar/`                                                                             | `id`, `cliente`, `cuenta_bancaria`, `cobro_detalles[].cxc`  |
| Facturas proveedor       | `GET/POST /api/v1/finanzas/facturas-proveedor/`       | CRUD estándar                                                                                             | `id`, `oc`, `recepcion`, `proveedor`, `factura_proveedor_detalles[].oc_detalle` |
| Cuentas por pagar        | `GET/POST /api/v1/finanzas/cuentas-por-pagar/`        | CRUD estándar                                                                                             | `id`, `factura_proveedor`, `proveedor`                      |
| Pagos                    | `GET/POST /api/v1/finanzas/pagos/`                    | `POST /pagos/{id}/cancelar/`                                                                              | `id`, `proveedor`, `cuenta_bancaria`, `pago_detalles[].cxp` |
| Bancos                   | `GET/POST /api/v1/finanzas/bancos/`                   | CRUD estándar                                                                                             | `id`                                                        |
| Cuentas bancarias        | `GET/POST /api/v1/finanzas/cuentas-bancarias/`        | `GET /cuentas-bancarias/{id}/resumen/`                                                                    | `id`, `banco`, `moneda`                                     |
| Movimientos bancarios    | `GET/POST /api/v1/finanzas/movimientos-bancarios/`    | `POST /movimientos-bancarios/{id}/cancelar/`                                                              | `id`, `cuenta_bancaria`, `cobro`, `pago`                    |
| Conciliaciones bancarias | `GET/POST /api/v1/finanzas/conciliaciones-bancarias/` | `POST /preparar/`, `POST /{id}/cerrar/`, `POST /{id}/cancelar/`                                           | `id`, `cuenta_bancaria`                                     |
| Notas de crédito         | `GET/POST /api/v1/finanzas/notas-credito/`            | `POST /notas-credito/{id}/cancelar/`                                                                      | `id`, `factura`, `cliente`, `nota_credito_detalles[].factura_detalle` |
| Cuentas contables        | `GET/POST /api/v1/finanzas/cuentas-contables/`        | CRUD estándar                                                                                             | `id`, `cuenta_padre`                                        |
| Centros de costo         | `GET/POST /api/v1/finanzas/centros-costo/`            | CRUD estándar                                                                                             | `id`                                                        |
| Plan contable            | `GET/POST /api/v1/finanzas/configuraciones-contables/` | `GET /conceptos/`, `GET /estado/`                                                                        | `id`, `cuenta_contable`, `centro_costo`                     |
| Contabilización (switch) | `GET/POST /api/v1/finanzas/parametros-contabilidad/`  | CRUD estándar                                                                                             | `id`, `empresa`                                             |
| Pólizas                  | `GET/POST /api/v1/finanzas/polizas/`                  | `POST /polizas/{id}/contabilizar/`, `POST /polizas/{id}/validar-cuadre/`, `POST /polizas/{id}/cancelar/`  | `id`, `sucursal`, `centro_costo`, `poliza_detalles[].cuenta_contable` |
| Alertas de mora          | `GET /api/v1/finanzas/alertas-mora/`                  | `POST /alertas-mora/generar/`                                                                             | `id`, `cuenta_por_cobrar`, `cuenta_por_pagar`               |
| Dashboard                | `GET /api/v1/finanzas/dashboard/`                     | lectura agregada de la empresa activa; filtros `fecha_inicio`, `fecha_fin`, `moneda_id`                   | `moneda_id`                                                 |

### Pólizas automáticas — avance

> **La contabilización automática está APAGADA.** Nace apagada por empresa y se enciende a
> mano, después de que Contabilidad valide el plan de cuentas. Mientras tanto el código está
> desplegado sin generar un solo asiento.

- [x] **PR 1 · Cimientos** — sin cambio de comportamiento: fecha contable fijable, folio
  atómico por `SerieFolio` (antes `MAX+1`, con carrera), enganche de contrapóliza,
  `created_at`/`updated_at`, y ya no se puede editar por PATCH una póliza contabilizada.
- [x] **PR 2 · Plan contable configurable** — `ConfiguracionContable` (concepto → cuenta),
  el interruptor `ParametrosContabilidad`, cuenta contable por banco, API y comando de siembra.
- [ ] **PR 3 · Motor + factura de cliente** — generar/previsualizar/reversar, conversión a
  moneda base (facturan en MXN y USD), y `GET /facturas/{id}/previsualizar-poliza/`.
- [ ] **PR 4 · Factura de proveedor, cobro y pago**
- [ ] **PR 5 · Nota de crédito y movimiento bancario**
- [ ] **PR 6 · Nómina**
- [ ] **PR 7 · Constraints sobre datos existentes** (cargo XOR abono, folio único, `uq_cxc_factura`)
- [ ] **PR 8 · IVA PPD** — hoy todo se trata como PUE
- [ ] **PR 9 · Sucursal persistida** en `Cobro`, `Pago` y `CuentaBancaria`

**Encendido en producción:** mergear con el candado apagado → sembrar el plan y ajustarlo al
catálogo real → Contabilidad revisa con `previsualizar-poliza/` una muestra de facturas en
pesos y dólares → encender **una** empresa → encender el resto. Apagar el interruptor detiene
la generación al instante; lo ya creado se corrige con contrapóliza, no borrándolo.

**Pendientes con Contabilidad:** IVA PPD (hoy todo PUE); compras a inventario o a gasto —y
que `inventarios` no genera pólizas, así que **no hay costo de ventas automático**—; la fecha
de la contrapóliza; y quién puede editar el plan contable.

**Decisiones tomadas:** la póliza nace **Contabilizada**; cancelar el documento genera
**contrapóliza** y deja la original Cancelada; el mayor se lleva en la moneda base de la
empresa.

### Plan contable (pantalla de configuración)

Define con qué cuenta responde la empresa a cada concepto contable. Es lo que el sistema
usará para generar las pólizas solo; hoy **la generación automática está apagada**.

**Armar la pantalla con dos llamadas:**

```http
GET /api/v1/finanzas/configuraciones-contables/estado/
```

Devuelve todo lo que necesita la vista: el interruptor y los 16 conceptos, cada uno diciendo
si ya tiene cuenta o no. Ideal para una tabla con un renglón por concepto y un selector de
cuenta.

```json
{
  "empresa": 1,
  "contabilizacion_automatica": false,
  "fecha_inicio_contabilizacion": null,
  "conceptos": [
    { "clave": "Clientes", "nombre": "Clientes (cuentas por cobrar)", "configurado": true,  "cuenta_codigo": "1120" },
    { "clave": "IvaTrasladado", "nombre": "IVA trasladado", "configurado": false, "cuenta_codigo": null }
  ]
}
```

```http
GET /api/v1/finanzas/cuentas-contables/?activo=true
```

Para llenar el selector de cuentas. Solo son elegibles las que tienen
`acepta_movimientos: true`.

**Asignar una cuenta a un concepto:**

```http
POST /api/v1/finanzas/configuraciones-contables/
{ "concepto": "IvaTrasladado", "cuenta_contable": 42 }
```

La empresa la pone el servidor. Responde **400** si la cuenta es de otra empresa, está dada
de baja, es de agrupación (`acepta_movimientos: false`), o si ese concepto ya tiene una
cuenta activa. El error viene por campo: `cuenta_contable`, `centro_costo` o `concepto`.

Para **cambiar** la cuenta de un concepto, haz `PATCH` sobre la fila existente. `DELETE` es
baja lógica y libera el concepto.

Campos de lectura extra en cada fila: `concepto_nombre`, `cuenta_codigo`, `cuenta_nombre`.

Otros endpoints: `GET /configuraciones-contables/conceptos/` devuelve el catálogo plano
(`clave`, `nombre`) por si prefieres armar el formulario tú; `GET /configuraciones-contables/?concepto=Clientes`
filtra.

**Nómina** es el único concepto que usa `clave`: manda cada código de percepción o deducción
a su cuenta (`{"concepto": "PercepcionNomina", "clave": "PER010", "cuenta_contable": 51}`).
Una fila con `clave: ""` es la regla general a la que caen los códigos sin cuenta propia.

### Encender la contabilización automática

Nace **apagada** en cada empresa, a propósito: primero se configura y se revisa el plan, y
solo después se enciende.

```http
POST /api/v1/finanzas/parametros-contabilidad/
{ "contabilizacion_automatica": true, "fecha_inicio_contabilizacion": "2026-01-01" }
```

`fecha_inicio_contabilizacion` es opcional y evita que editar un documento viejo genere un
asiento retroactivo: solo se contabiliza lo fechado de ese día en adelante.

**No se enciende sin plan de cuentas (auditoría 14 dic 2026).** Encenderla (`POST` con `true` o
`PATCH` de `false` a `true`) exige una cuenta activa y de movimientos para cada concepto que usa
el motor: Clientes, Ingresos por ventas, IVA trasladado, Devoluciones y rebajas sobre ventas,
Proveedores, Compras / inventario, IVA acreditable y las dos contrapartidas de movimientos
bancarios; además `Bancos` o una cuenta contable en cada cuenta bancaria activa y, si hay cuentas
bancarias en otra moneda, Utilidad y Pérdida cambiaria. Si falta algo →
`400 {"contabilizacion_automatica": "No se puede encender la contabilización automática: faltan cuentas para …"}`
con todo lo que falta. Apagarla o mover la fecha siempre se puede. `GET configuraciones-contables/estado/`
trae `faltan_para_encender` (lista de textos; vacía si se puede encender) para mostrarlo antes.

Una vez creada la fila, se prende y apaga con `PATCH`. Apagarla detiene la generación al
instante; las pólizas ya creadas se quedan.

**Mientras esté apagada no cambia nada** en facturas, cobros ni pagos. Cuando se encienda,
el backend avisará qué cambia en cada flujo.

### Cuenta contable de un banco

`CuentaBancaria` acepta `cuenta_contable` (opcional): cada banco se asienta en su propia
cuenta. Si se deja vacía, se usa el concepto `Bancos` del plan contable. Mismo 400 por campo
si la cuenta es de otra empresa, está de baja o es de agrupación.

### Query params realmente soportados

**Fechas (EC-1016).** Aplica a facturas, cuentas por cobrar, notas de crédito, pólizas, facturas de proveedor, cuentas por pagar, cobros, pagos, movimientos bancarios y conciliaciones bancarias (#1580):

- `fecha_inicio` y `fecha_fin` (alias `fecha_desde` y `fecha_hasta`), solo en formato `AAAA-MM-DD` (`20260101` o `2026-W01-1` → `400`). Son opcionales e incluyen ambos extremos. Vacías o con solo espacios no filtran.
- `fecha_inicio` y `fecha_fin` tienen prioridad sobre su alias. El alias solo se lee, y se valida, si el nombre principal va vacío o con solo espacios.
- Filtran por `fecha_emision`, salvo en pólizas y movimientos bancarios (`fecha`), cobros (`fecha_cobro`) y pagos (`fecha_pago`).
- En conciliaciones bancarias el rango se **traslapa** con el periodo de la conciliación: `fecha_final >= fecha_inicio` del filtro y `fecha_inicio <= fecha_fin` del filtro. Una fecha del periodo vacía (`null`) es un extremo abierto: la conciliación no desaparece al filtrar (#1581).
- Fecha mal formada o inexistente → `400 {"fecha_inicio": ["Usa el formato AAAA-MM-DD."]}`, o con la clave `fecha_fin`. La clave es esa aunque se use el alias.
- Rango invertido → `400 {"fecha_fin": ["No puede ser anterior a fecha_inicio."]}` (antes, lista vacía).

**OpenAPI (#1587, #1596).** `/api/docs/` publica los filtros de `cuentas-por-cobrar/` y `facturas-proveedor/` (se leen a mano y drf-spectacular no los veía). `search` ya no se publica en los listados que no lo usan (sin `search_fields`): ahí nunca tuvo efecto.

**Estatus (#1586, #1591, #1595).** Aplica a cuentas por cobrar, facturas, pólizas, facturas de proveedor, cuentas por pagar, cobros, pagos, movimientos bancarios, conciliaciones bancarias y notas de crédito:

- `estatus`: uno o varios separados por coma (`?estatus=Pendiente,Parcial`), como en OC y recepciones (EC-782). Cada valor con la mayúscula exacta del catálogo del documento (`Pendiente`, no `pendiente`). Vacío o con solo espacios y comas (`?estatus=,`, #1636) no filtra.
- Un valor fuera del catálogo → `400 {"estatus": ["Estatus inexistente. Usa Pendiente, Parcial, Pagada, Cancelada."]}` (el mensaje lista los del documento). Antes respondía `200` con lista vacía.
- Catálogos: CxC y CxP `Pendiente`, `Parcial`, `Pagada`, `Cancelada`; facturas y notas de crédito `Borrador`, `Emitida`, `Cancelada`; pólizas `Borrador`, `Contabilizada`, `Cancelada`; facturas de proveedor `Borrador`, `Registrada`, `Cancelada`; cobros y pagos `Borrador`, `Aplicado`, `Cancelado`; movimientos bancarios `Pendiente`, `Conciliado`, `Cancelado`; conciliaciones `Borrador`, `Cerrada`, `Cancelada`.

**Vendedor y cliente (EC-1016).** Aplica a facturas, cuentas por cobrar y notas de crédito:

- `vendedor={id}`: devuelve las filas cuyo campo `vendedor` es ese id, con la regla de `GET /facturas/`. Solo filtra el listado (en facturas, también `onboarding/` sin `?pedido=`); el detalle lo ignora.
- En notas de crédito, el vendedor es el de su factura. En cuentas por cobrar también: puede no ser el del `cliente` de la CxC, que es editable. Si la factura es de otra empresa, la CxC no sale con este filtro, porque su `vendedor` es `null`.
- Si no hay coincidencias, responde `200 []`, exista o no el usuario y sea de la empresa que sea. No hay un valor para filtrar las filas sin vendedor.
- `vendedor`, `cliente` o `cliente_id` inválido → `400 {"vendedor": ["Debe ser un entero válido."]}` o `400 {"cliente": ["Debe ser un entero válido."]}`. La clave es `cliente` también para `cliente_id`. El mensaje va en una lista (#1627). Vacíos o con solo espacios no filtran.
- `cliente` tiene prioridad sobre `cliente_id`, que solo se lee, y se valida, si `cliente` va vacío o con solo espacios: `?cliente=5&cliente_id=abc` filtra por el cliente 5.

Estos `400` también llegan a un usuario sin empresa. Salvo el de `vendedor`, también se validan en el detalle.

**Responsable y usuario de creación (EC-1021).** Aplica a cuentas por pagar y facturas de proveedor (`responsable`) y a pólizas (`usuario_creacion`):

- `responsable={id}` en `cuentas-por-pagar/` y `facturas-proveedor/` (también con `?ligero=1`): devuelve las filas cuyo campo `responsable` es ese id, con la misma regla del campo (ver "Campos de relaciones en los listados de Finanzas"). Una factura de una SM no sale aunque su OC sea de ese usuario; tampoco una sin OC o con OC de otra empresa. En cuentas por pagar, si la factura de proveedor es de otra empresa la CxP no sale, porque su `responsable` es `null`.
- `usuario_creacion={id}` en `polizas/` (también con `?ligero=1`): devuelve las pólizas que dio de alta ese usuario, el mismo de `usuario_creacion_nombre`.
- Solo filtran el listado; el detalle los ignora y no los valida. No hay un valor para filtrar las filas sin responsable o sin usuario.
- Si no hay coincidencias, responde `200 []`, exista o no el usuario y sea de la empresa que sea: nunca se ven filas de otra empresa.
- Inválido → `400 {"responsable": ["Debe ser un entero válido."]}` o `400 {"usuario_creacion": ["Debe ser un entero válido."]}`, también para un usuario sin empresa. Vacíos o con solo espacios no filtran.

#### Facturas

- `cliente`, `cliente_id`
- `vendedor`
- `estatus`
- `folio`
- `moneda`, `moneda_id`
- `pedido`, `pedido_id`
- `saldo_pendiente`
- `fecha_inicio`, `fecha_fin`
- `ordering`

#### Cuentas por cobrar

- `cliente`, `cliente_id`
- `vendedor`
- `factura`, `factura_id`
- `estatus`
- `saldo_pendiente`
- `vencidas`
- `sucursal`, `sucursal_id` (#1622): la de la factura. No entero → `400`.
- `cobrable`: `true` = solo las que admiten cobro (saldo > 0, CxC no cancelada y CFDI de la factura sin cancelar, sin cancelación solicitada o en curso y sin timbrado pendiente). Para el selector de CxC del alta de cobros.
- `fecha_inicio`, `fecha_fin`
- `ordering`

Cada CxC trae `factura_cfdi_cancelado`, `factura_cfdi_cancelacion_solicitada`, `factura_cfdi_pendiente` y `cobrable` (misma regla que el filtro), más `motivo_no_cobrable` (null si es cobrable) y su texto `motivo_no_cobrable_display` (#1328). Motivos, en el orden en que se evalúan: `CXC_CANCELADA`, `FACTURA_CANCELADA`, `CFDI_CANCELADO`, `CANCELACION_SOLICITADA`, `CANCELACION_EN_CURSO`, `CFDI_PENDIENTE`, `SALDO_CERO`. Aplicar un cobro sobre una CxC no cobrable responde `400 cobro_detalles` con un mensaje por causa (#1330).

Cada CxC (listado, detalle y respuestas de `PUT`/`PATCH`) trae también `factura_metodo_pago` (EC-1107): `"PUE"`, `"PPD"`, `"NA"` o `null`. Es el `metodo_pago` del pedido de la factura (la factura no guarda uno propio), con la regla del timbrado: `null` si la factura no tiene pedido, si el pedido es de otra empresa que la factura o si no tiene método, y también si la factura es de otra empresa que la CxC (como los demás datos de la factura). Es el mismo dato que decide si un cobro lleva REP.

#### Facturas proveedor

- `proveedor`, `proveedor_id`
- `responsable`
- `estatus`
- `folio`
- `moneda`, `moneda_id`
- `oc`, `orden_compra`, `orden_compra_id`
- `recepcion`, `recepcion_id`
- `salida_maquila`
- `sin_cxp` (#1624): `true`, solo las facturas sin ninguna CxP (también cuenta una `Cancelada`: el alta de otra se rechaza, `uq_cxp_factura_proveedor`); `false`, solo las que tienen una; vacío no filtra; otro valor → `400 {"sin_cxp": ["Debe ser true o false."]}`. Para «Registrar CxP faltante»: `?proveedor=<id>&estatus=Registrada&sin_cxp=true`, sin descargar las CxP.
- `fecha_inicio`, `fecha_fin`
- `ordering`
- `ligero` (EC-1015)

`ligero` no filtra: cambia lo que trae cada factura. Es opcional y solo aplica al listado; el detalle, las escrituras, `cancelar/` y `ajustar-maquila/` lo ignoran. Con los mismos filtros, y sin `ordering` o con uno válido en los dos modos, trae las mismas facturas en el mismo orden, salvo los empates de `ordering`, cuyo orden no está garantizado. `ordering=factura_proveedor_detalles` no es válido con `ligero=true`.

- `true` (`1`, `si`, `yes`): cada factura trae `num_partidas` en lugar de `factura_proveedor_detalles`. Los demás campos no cambian. `num_partidas` es un entero con el total de partidas (`0` si no tiene) y no sirve para `ordering`.
- `false` (`0`, `no`), vacío o sin el parámetro: el listado completo, con las partidas.
- Otro valor → `400 {"ligero": ["Debe ser true o false."]}`.

#### Cuentas por pagar

- `proveedor`, `proveedor_id`
- `responsable`
- `estatus`
- `saldo_pendiente`
- `vencidas`
- `folio`
- `moneda`, `moneda_id`
- `factura_proveedor`, `factura_proveedor_id`
- `sucursal`, `sucursal_id` (#1622): la de la factura de proveedor. No entero → `400`.
- `fecha_inicio`, `fecha_fin`
- `ordering`

**Sucursal de CxP y CxC (#1622).** Listado y detalle traen `sucursal_id`, `sucursal_nombre` y `sucursal_codigo`, los de su factura (de proveedor en CxP), de solo lectura y sin consultas extra. Un pago o cobro es de una sola sucursal (EC-874): agrupa o bloquea por `sucursal_id` al elegir documentos en lugar de esperar el `400 {"sucursal"}`. Con una factura de otra empresa (#1518) salen en `null`.

**Moneda y tipo de cambio de la CxP (#1854).** La CxP guarda `moneda` (id) y `tipo_cambio` (pesos por unidad; `null` en MXN), los de su factura de proveedor: los copia al nacer (al registrarse la factura o con `POST cuentas-por-pagar/`), al re-apuntarla a otra factura y al revivir una `Cancelada` por su factura re-registrada o por `PUT`/`PATCH` a un estatus vivo. Si la revive un pago aplicado (`pagos`), no los copia: conserva los que tenía. Son de solo lectura: si llegan en el body se ignoran. Listado, detalle y respuestas de escritura los traen sin consultas extra; una CxP anterior a #1854 responde la `moneda` de su factura y `tipo_cambio: null` (no se rellenan), y con una factura de otra empresa (#1518) salen en `null`. Los pagos no cambian.

**Errores de pagos y cobros (#1621, #1623, #1625).**
- Un pago con una cuenta bancaria inactiva responde como una cuenta de otra empresa (`400 {"cuenta_bancaria": [...]}`, igual que cobros), y aplicar un Borrador cuya cuenta se desactivó después → `400 {"cuenta_bancaria": ["La cuenta bancaria está inactiva."]}` sin tocar saldos.
- Los mensajes nombran la cuenta por el folio de su factura: «Importe 150.00 excede saldo 100.00 de la CxP de la factura F-123.», «La CxC de la factura F-9 está en otra moneda que la cuenta bancaria.». Sin folio, si la cuenta no existe o si la factura es de otra empresa, con el id: «la CxP 12».
- **`X-Error-Code` (#1639).** El alta con `Idempotency-Key` (EC-1031) y el `409` de concurrencia de finanzas traen un código estable en el encabezado `X-Error-Code` (expuesto por CORS); el cuerpo y los textos no cambian. Para distinguirlos, el front lee el código, no el texto:
  - `operacion_concurrente`: `409 ["Otra operación está modificando..."]`. Otra petición tiene el bloqueo (con la misma clave, la original puede seguir guardando): **reintentable**.
  - `idempotency_conflict`: `409 {"detail": "El cobro registrado con este envío ya fue eliminado."}` (o pago). Se registró y luego se eliminó: definitivo.
  - `idempotency_key_invalid`: `400 {"idempotency_key": [...]}`, la clave no es un UUID.
  - `idempotency_mismatch`: `400 {"idempotency_key": [...]}`, la clave ya se usó con otro body.
  - `registro_duplicado` (auditoría 14 dic 2026): `409 ["Otra operación registró este mismo dato al mismo tiempo. Recarga y revisa antes de volver a intentar."]`. Un índice único rechazó la segunda de dos escrituras simultáneas (antes salía `500` en HTML). **No reintentar a ciegas**: recargar el documento y revisar.
  - Los demás errores (validación, permisos, `404`) no lo traen.
- Una CxP/CxC repetida en las líneas responde el mismo texto al validar el cuerpo y al aplicar un Borrador, en `pago_detalles`/`cobro_detalles` y en lista: `["La CxC de la factura F-1 aparece más de una vez en el cobro."]`; con varias, «La CxC de la factura F-1 y la CxC de la factura F-2 aparecen más de una vez en el cobro.».
- Empresa de cada línea (EC-1111 en cobros, #1889 en pagos): una CxC/CxP entra solo si ella **y** su factura (de cliente o de proveedor) son de la empresa del documento. Se revisa al crear el pago o el cobro, al reemplazar las líneas del cobro en Borrador, al aplicarlos y en el inline del admin: `400 {"pago_detalles": ["La CxP 12 no pertenece a la misma empresa que el pago."]}` (`cobro_detalles` y «La CxC 12 … que el cobro.» en cobros). Nombra la línea por su id, sin el folio ni otro dato de la otra empresa. Las líneas del pago solo se escriben al crearlo.

#### Cobros

La lectura del cobro (listado, `?ligero=1` y detalle) trae dos campos de EC-1107:

- `factura_metodo_pago` en cada línea de `cobro_detalles`, junto a `factura_id` y `factura_folio`: `"PUE"`, `"PPD"`, `"NA"` o `null`, con la regla de `cuentas-por-cobrar/` (`null` también si la factura es de otra empresa que el cobro). No confundir con `metodo_pago` del cobro, que es la forma de cobro (Efectivo, Transferencia, Tarjeta, Cheque).
- `facturas_ppd` (bool) en el cobro: `true` solo si tiene líneas y todas son de facturas cuyo `factura_metodo_pago` es `"PPD"`; si no, `false`. Es la condición de las facturas que exige `timbrar-rep/` (el REP es todo o nada: una factura que no es PPD lo rechaza completo), **no** si el REP se puede timbrar: el cobro aplicado y activo, sin `rep_uuid` ni `rep_pendiente`, las facturas timbradas y vigentes, la moneda y el receptor se siguen validando al timbrar. En `?ligero=1` sale de la misma consulta, sin las líneas.

Las respuestas de escritura (alta, edición, aplicar, cancelar, `timbrar-rep/`, `cancelar-rep/`) no traen ninguno de los dos.

- `cliente`, `cliente_id`
- `metodo_pago`
- `estatus`
- `cuenta_bancaria`, `cuenta_bancaria_id`
- `referencia`, `referencia_operacion`
- `fecha_inicio`, `fecha_fin`
- `ordering`

#### Pagos

- `proveedor`, `proveedor_id`
- `metodo_pago`
- `estatus`
- `cuenta_bancaria`, `cuenta_bancaria_id`
- `referencia`, `referencia_operacion`
- `fecha_inicio`, `fecha_fin`
- `ordering`

#### Movimientos bancarios

- `cuenta_bancaria`, `cuenta_bancaria_id`
- `tipo_movimiento`
- `estatus`
- `origen`
- `concepto`
- `referencia`
- `cobro`, `cobro_id`
- `pago`, `pago_id`
- `fecha_inicio`, `fecha_fin`
- `ordering`

#### Conciliaciones bancarias

- `cuenta_bancaria`, `cuenta_bancaria_id`
- `estatus`
- `fecha_inicio`, `fecha_desde`
- `fecha_fin`, `fecha_hasta`
- `ordering`

#### Notas de crédito

El listado trae `vendedor` (id) y `vendedor_nombre`: ver "Campos de relaciones en los listados de Finanzas".

- `cliente`, `cliente_id`
- `vendedor`
- `estatus`
- `folio`
- `factura`, `factura_id`
- `motivo`
- `fecha_inicio`, `fecha_fin`
- `ordering`

#### Alertas de mora

- `tipo_cuenta`
- `nivel`
- `cuenta_por_cobrar`, `cxc`
- `cuenta_por_pagar`, `cxp`
- `notificado`
- `ordering`

#### Dashboard

- `empresa`, `empresa_id`
- `fecha_inicio`, `fecha_desde`
- `fecha_fin`, `fecha_hasta`
- `moneda`, `moneda_id`

### Bodies mínimos recomendados

> Alta de líneas hijas corregida (ver [Historial de correcciones](#historial-de-correcciones---alta-de-lineas-hijas-en-finanzas)). Los ejemplos de abajo ya funcionan.

#### Cobro

```json
{
  "cliente": 15,
  "cuenta_bancaria": 3,
  "fecha_cobro": "2026-09-03",
  "metodo_pago": "Transferencia",
  "referencia_operacion": "SPEI-001",
  "total_cobrado": "500.00",
  "estatus": "Aplicado",
  "cobro_detalles": [
    {
      "cxc": 22,
      "importe_aplicado": "500.00"
    }
  ]
}
```

No mandes `cobro` dentro de `cobro_detalles`: es read-only, lo asigna el backend.

#### Pago

```json
{
  "proveedor": 8,
  "cuenta_bancaria": 3,
  "fecha_pago": "2026-09-03",
  "metodo_pago": "Transferencia",
  "referencia_operacion": "SPEI-002",
  "total_pagado": "2000.00",
  "estatus": "Aplicado",
  "pago_detalles": [
    {
      "cxp": 14,
      "importe_aplicado": "2000.00"
    }
  ]
}
```

No mandes `pago` dentro de `pago_detalles`: mismo caso.

#### Póliza

```json
{
  "sucursal": 2,
  "centro_costo": 4,
  "tipo": "Diario",
  "concepto": "Registro manual de gastos de viaje",
  "poliza_detalles": [
    { "cuenta_contable": 101, "centro_costo": 4, "cargo": "1160.00", "abono": "0.00", "orden": 1 },
    { "cuenta_contable": 208, "centro_costo": 4, "cargo": "0.00", "abono": "1160.00", "orden": 2 }
  ]
}
```

- `poliza` no va en el renglón: es read-only.
- El cuadre (cargos == abonos) no se valida al crear, solo en `contabilizar`/`validar-cuadre`. Puedes crear una póliza descuadrada en Borrador.
- **Al centavo (auditoría 14 dic 2026):** `contabilizar/` y `validar-cuadre/` ya no toleran 0.01 de diferencia (POL-000008 se contabilizó con 99.99 contra 100.00). `cuadre_correcto` de la póliza y de la balanza también es exacto.
- Cada renglón puede referenciar `factura`, `factura_proveedor`, `pago`, `cobro`, `movimiento_bancario` — se valida misma empresa, no coherencia de negocio.

#### Nota de crédito

```json
{
  "factura": 55,
  "cliente": 15,
  "motivo": "Descuento por devolución parcial",
  "estatus": "Emitida",
  "subtotal": "100.00",
  "impuestos": "16.00",
  "total": "116.00",
  "nota_credito_detalles": [
    { "factura_detalle": 210, "cantidad": "1", "precio_unitario": "100.00", "impuesto": "16.00", "subtotal": "100.00", "total": "116.00" }
  ]
}
```

- `factura_detalle` debe ser de la misma `factura` de la nota, si no → 400.
- **Permiso:** toda escritura (`POST`, `PATCH`, `PUT`, `DELETE`, `cancelar/`, `timbrar/`) exige `E-FIN-FACTURAS`; sin él → `403` y no se toca nada. Leer exige `R-CONTABILIDAD`.
- **Factura válida:** activa (`activo: true`), no cancelada ni en cancelación, con CxC no cancelada y saldo suficiente. Si no → `400` con `factura` o `total`.
- **Importes (#1537, #1618, #1619, #1620):**
  - `subtotal`, `impuestos` y `total` no pueden ser negativos → `400 {"<campo>": ["No puede ser negativo."]}`. Para emitir, `total` mayor a 0 → `400 {"total": ["El total debe ser mayor a 0 para emitir la nota."]}`; un Borrador en 0 sí se guarda.
  - `subtotal + impuestos` debe dar `total` (±0.01) → si no, `400 {"non_field_errors": ["subtotal (X) + impuestos (Y) debe ser igual a total (Z)."]}`. Con ese centavo de diferencia la póliza cuadra igual: Devoluciones se queda con el redondeo (total - impuestos). Es una regla entre los tres campos: sale en `non_field_errors` (antes en `total`, aunque el campo mal capturado fuera otro). `timbrar/` responde lo mismo para una nota vieja que no cuadra.
  - Se validan al crear, al emitir (alta `Emitida` o paso de `Borrador` a `Emitida`) o cuando la petición cambia alguno de los tres. Reenviar los mismos importes o solo `estatus` no revalida: una nota anterior a la regla que no cuadra sigue admitiendo `observaciones`. En una nota `Emitida` los importes no se editan (`400` en el campo, #615).

**Emitir** (`POST` con `estatus: "Emitida"`, o `PATCH {"estatus": "Emitida"}` sobre un Borrador). En la empresa de Facturama además timbra el CFDI de egreso. Cómo manejar la respuesta en Next.js:

| Respuesta | ¿Trae `nota_credito`? | Cómo quedó | Qué hacer |
|---|---|---|---|
| `201`/`200` | — (el cuerpo es la nota) | `Emitida`, CxC rebajada, con `cfdi_uuid` y póliza | Éxito |
| `400` sin `nota_credito` (claves `cfdi`, `factura`, `subtotal`, `impuestos`, `total`, `non_field_errors`, `estatus`, `configuracion_contable`, `cuenta_contable`, `poliza`) | No | **No se guardó nada** | Mostrar el error del campo, corregir y reintentar |
| `400` + `nota_credito.estatus` `Cancelada` (POST) o `Borrador` (PATCH) | Sí | Facturama rechazó; CxC sin cambios | Corregir; por PATCH se reintenta sobre la misma nota |
| `400` + `nota_credito.estatus` `Emitida` y `cfdi_pendiente: true` | Sí | CxC rebajada; Facturama no confirmó | **No reintentar**: `POST /notas-credito/{id}/conciliar-cfdi/` |
| `400` + `nota_credito.estatus` `Emitida` con `cfdi_uuid` y `cfdi_pendiente: false` | Sí | CxC rebajada y timbrada; **falló la póliza** | No hay nada que conciliar: revisar la configuración contable (#905) |
| `403` | No | Nada | Sin `E-FIN-FACTURAS` |

- Regla simple: **si el 400 trae `nota_credito`, la nota existe** con `id` (número) y `estatus`; refresca esa nota en lugar de crear otra. Si no lo trae, no se guardó nada.
- La configuración contable se valida antes de timbrar, así que un error de cuentas nunca deja una nota timbrada sin póliza.
- Volver a mandar `{"estatus": "Emitida"}` sobre una nota que ya está `Emitida` responde `200` sin hacer nada (no aplica dos veces). Para saber si el CFDI quedó, lee `cfdi_uuid` y `cfdi_pendiente` de la respuesta, no el código HTTP.
- **Cancelar (auditoría 14 dic 2026):** `POST /notas-credito/{id}/cancelar/` con `{"motivo", "motivo_sat"}`. Una nota timbrada cancela **primero su CFDI de egreso ante el SAT** (Facturama) y solo con el SAT confirmado (`canceled`) se cancela en el ERP: devuelve el importe a la CxC una sola vez y genera la contrapóliza. Ver «Finanzas - Notas de crédito: reintentos y cancelación ante el SAT».

#### Factura de proveedor

```json
{
  "proveedor": 8,
  "sucursal": 2,
  "oc": 30,
  "recepcion": 44,
  "moneda": 1,
  "factura_proveedor_detalles": [
    {
      "oc_detalle": 120,
      "recepcion_detalle": 88,
      "producto": 300,
      "cantidad": "10",
      "precio_unitario": "50.00",
      "subtotal": "500.00",
      "total": "500.00"
    }
  ]
}
```

- `oc_detalle` debe ser de la `oc` del encabezado y `recepcion_detalle` de la `recepcion`; si no coinciden → 400.
- `tipo_cambio` (opcional; en moneda extranjera, obligatorio si no hay DOF ni OC de donde tomarlo): ver «Tipo de cambio de `facturas-proveedor` (#1854)».
- Al quedar `Registrada` —al crearla ya con ese estatus o al pasarla de `Borrador` a `Registrada` con `PUT`/`PATCH`— se genera su CxP (total, saldo, vencimiento, moneda y tipo de cambio de la factura; si ya tenía una `Cancelada` se revive en la misma fila) y su póliza de diario (compras e IVA acreditable contra proveedores), esta última sólo si la empresa tiene la contabilización activa. Una factura en `Borrador` no genera nada. `POST cuentas-por-pagar/` con `factura_proveedor` sigue existiendo para una factura ya `Registrada` que aún no tenga CxP.
- `sucursal` debe ser la de la `oc` y la de la `recepcion`; si no → `400` con `sucursal`. Sólo se valida cuando el body trae `sucursal`, `oc` o `recepcion`.

#### Pólizas y conciliaciones bancarias

- **Permiso:** toda escritura en `polizas/` y `conciliaciones-bancarias/` (`POST`, `PATCH`, `PUT`, `DELETE`, `cerrar/`, `cancelar/`, `preparar/`) exige `E-FIN-FACTURAS`; sin él → `403`. Excepción: `POST polizas/validar-cuadre/` sólo calcula: exige `R-CONTABILIDAD`, no `E-FIN-FACTURAS`.
- **Pólizas, campos de solo lectura (#892, #896, #1573):** `estatus`, `origen_tipo`, `origen_id`, `poliza_reversa_de`, `usuario_creacion`, `folio` y `folio_consecutivo` se ignoran si llegan en `POST`/`PATCH`. El folio lo asigna el servidor también en el alta manual: un consecutivo por empresa (todas sus sucursales comparten la serie de pólizas), único por empresa en la base (`uq_poliza_empresa_folio`). La póliza nace en `Borrador` y su estatus cambia solo con `contabilizar/` (exige cuadre) y `cancelar/`; origen y reversa los pone el motor; `usuario_creacion` es quien la da de alta.
- **`DELETE polizas/{id}/` solo en `Borrador` (#1562)**, como facturas y facturas de proveedor: una `Contabilizada` → `400 ["No se puede eliminar una póliza contabilizada. Cancelela primero."]`; una `Cancelada` → `400 ["Solo se puede eliminar una póliza en Borrador; la cancelada se conserva con su motivo."]` y sigue visible con su motivo, fecha y usuario de cancelación.
- **Filtros booleanos de finanzas (#899):** `activo`, `acepta_movimientos`, `saldo_pendiente`, `vencidas` y `notificado` aceptan `true/1/si/yes` y `false/0/no` (o vacío). Otro valor → `400 {"<campo>": ["Debe ser true o false."]}`. Vacío o con solo espacios (`?activo=%20`) cuenta como ausente (#1608): en los catálogos no filtra; en `clientes-contabilidad/` deja el valor por omisión (solo activos). Antes `%20` traía las bajas.
- **Facturas eliminadas (#857, #858):** `cancelar/` sobre una factura con `activo=false` → `400 {"estatus": "La factura está eliminada y no se puede cancelar."}`. Eliminar un Borrador regresa a existencia lo que su alta volvió a descontar (refacturación), igual que cancelarlo.
- **Cancelar una conciliación `Cerrada`:** sus movimientos bancarios regresan a `Pendiente` (salvo los que estén en otra conciliación cerrada) y la conciliación queda `Cancelada`. Refresca la lista de movimientos después.
- **Mientras está `Cerrada` (#1417):** sus movimientos no se cancelan (ni el movimiento ni el cobro/pago que lo generó) → `400 {"conciliacion"}` que nombra la conciliación; cancélala primero. Un borrador con movimientos cancelados después de prepararlo no se cierra → `400 {"conciliacion"}`: vuelve a `preparar/` el mismo periodo.

#### Clientes contabilidad

- `GET clientes-contabilidad/` devuelve sólo activos. `?activo=false` lista los dados de baja; `?activo=true` es lo mismo que no mandarlo.
- Ordenado por `nombre` y luego `id` (#1612; antes el orden lo decidía Postgres y podía cambiar entre páginas). `?ordering=nombre`, `-nombre`, `id` o `-id` lo cambian; otro campo se ignora.

#### Catálogos contables: plan de cuentas, centros de costo, bancos y cuentas bancarias (EC-1011)

- **Filtros del listado (#1606, #1608, #1612):** todos documentados en el OpenAPI.
  - `cuentas-contables/`: `codigo` y `nombre` (contiene), `tipo` (`Activo`, `Pasivo`, `Capital`, `Ingreso`, `Gasto`, `Costo`; otro → `400 {"tipo": ["Valor inexistente. Usa ..."]}`, antes `200 []`), `nivel` (entero; `abc` → `400 {"nivel": ["Debe ser un entero válido."]}`, antes `500`), `acepta_movimientos` y `activo`.
  - `centros-costo/`, `bancos/`, `cuentas-bancarias/`, `configuraciones-contables/`: `activo` (más sus filtros de texto).
- **`nombre` obligatorio al crear (#1609)** en `cuentas-contables/`, `centros-costo/` y `bancos/`: sin él, vacío o `null` → `400 {"nombre": [...]}`. Antes `POST {}` creaba un registro sin nombre. Un registro viejo sin nombre se sigue editando con `PATCH` sin mandarlo.
- **`created_at` es de solo lectura (#1610)** en todos los modelos de finanzas: si llega en el cuerpo se ignora.
- **Un banco, cuenta contable o centro de costo de otra empresa responde como inexistente (#1611)**: `400 {"<campo>": [...]}` con el mismo texto (`does_not_exist` de DRF) que un id que no existe (antes «no pertenece a la empresa», que confirmaba que el id existía).
- **Árbol del plan de cuentas (#1607):**
  - `cuenta_padre` no puede ser la propia cuenta ni una de sus subcuentas (a cualquier profundidad) → `400 {"cuenta_padre": ["Una cuenta no puede quedar bajo sí misma ni bajo una de sus subcuentas."]}`.
  - Con `cuenta_padre`, `nivel` es el de la padre + 1: si no se manda, el servidor lo calcula; si se manda otro → `400 {"nivel": ["Debe ser N: la cuenta padre <código> es de nivel M."]}`. `nivel` mínimo 1.
  - Cambiar el `nivel` de una cuenta con subcuentas directas que quedarían fuera de su nivel → `400 {"nivel": [...]}`.
  - Solo se valida al crear o cuando cambian `cuenta_padre` o `nivel`: una cuenta vieja incoherente se sigue editando (nombre, `activo`…) sin tocar el árbol.
- **`DELETE cuentas-contables/{id}/` de una cuenta usada en pólizas → `409`** (#1605) `{"detail": "No se puede eliminar porque tiene registros ligados: renglones de póliza. En su lugar, desactiva el registro."}`. Antes se borraba y sus renglones de póliza quedaban sin cuenta (`SET_NULL`); ahora la FK es `PROTECT`. Desactívala (`activo=false`) en su lugar.

#### Filtros del listado de pólizas (#1614, #1631)

- `GET polizas/?cuenta_contable=<id>`: las pólizas con al menos un renglón en esa cuenta, cada una una vez (sin duplicar por renglón; con `ligero` también). Un id que no es entero → `400 {"cuenta_contable": ["Debe ser un entero válido."]}`; una cuenta de otra empresa o inexistente → `200 []`. Antes se ignoraba y llegaban todas las pólizas. La consulta es la misma con o sin el filtro (un `EXISTS`, sin consultas extra).
- El OpenAPI documenta todos los filtros que lee el listado: `ligero`, `usuario_creacion`, `fecha_inicio`/`fecha_fin`, `tipo`, `estatus`, `folio`, `sucursal`, `centro_costo`, `origen_tipo`, `origen_id` y `cuenta_contable`; `cuentas-por-pagar/` documenta los suyos igual que `cuentas-por-cobrar/`.


#### Preparar conciliación

```json
{
  "cuenta_bancaria": 5,
  "fecha_inicio": "2026-09-01",
  "fecha_final": "2026-09-30",
  "saldo_estado_cuenta": "150000.00"
}
```

### Recomendación de implementación para Next.js

1. **Facturación por piezas (parcial)**: un pedido se factura en parcialidades, por talla.
   - `GET /facturas/onboarding/?pedido={id}` → piezas por talla para armar el formulario: `tallas[]` (por línea del pedido y, dentro de cada una, de chica a grande, el orden canónico de EC-1080; antes por `id`, #1828) con `pedido_detalle_talla`, `producto_nombre`, `talla_nombre`, `color_nombre` (color del renglón del pedido; `null` sin color, p. ej. muestras, EC-1093), `precio_unitario` (sin IVA), `cantidad_pedida`, `cantidad_facturada`, `cantidad_pendiente`, más `porcentaje_impuesto` y totales de piezas. Sin `?pedido=` sigue devolviendo el listado de facturas.
   - `POST /facturas/onboarding/` con `{"pedido": id, "factura_detalles": [{"pedido_detalle_talla": id, "cantidad": n}]}` → crea la factura (Borrador) con esas piezas. El servidor deriva renglón, producto, precio e IVA (`Pedido.iva`); rechaza con 400 en `factura_detalles` si una cantidad no es entera, viene repetida o excede lo pendiente.
   - `POST /facturas/desde-pedido/` factura **todo lo que quede pendiente** del pedido; 400 en `pedido` si ya no hay piezas pendientes.
   - `pedido`, `serie_folio` y `pedido_detalle_talla` solo aceptan registros de tu empresa: uno de otra empresa responde igual que un id inexistente (`400` por campo). `cantidad` es obligatoria por renglón.
   - Sin serie de folio activa de Factura en la empresa/sucursal → `400 {"serie_folio": [...]}` en `onboarding` y `desde-pedido`, sin crear nada.
   - **Folio sin repetir en la empresa (#1904).** El folio que sale de la serie (aquí y en `registrar-pendiente-cobro/` sin `folio`) salta los que ya tiene otra factura activa de la empresa, cancelada incluida (una eliminada no cuenta): uno capturado a mano o el de otra sucursal con la misma serie. La serie queda consumida hasta el folio libre, así que el consecutivo puede tener huecos. Sin folio libre en el rango de la serie → `400 {"serie_folio": ["Rango de folios agotado"]}`; con 1000 o más ocupados seguidos → `400 {"serie_folio": ["La serie de facturas choca con folios ya usados en la empresa; ajusta su folio actual."]}`. En los dos casos no se guarda nada. Las altas de la empresa toman el folio una a la vez (candado por empresa dentro de su transacción): dos simultáneas no repiten folio.
   - `POST /facturas/` y `PUT /facturas/{id}/` → `405`: el alta va por `onboarding/`, `desde-pedido/` o `registrar-pendiente-cobro/`; la edición, por `PATCH`.
   - En el alta, `serie_folio`, `activo` y `fecha_emision` se ignoran: la serie es la de la que sale el folio, la factura nace activa y `fecha_emision` es el día local.
   - `PATCH /facturas/{id}/` solo cambia `fecha_vencimiento` y `observaciones` (`fecha_emision` se ignora). Cambiar `pedido`, `serie_folio`, `activo` o mandar `factura_detalles` → `400`. Una factura `Cancelada` no se edita (`400`).
   - `DELETE /facturas/{id}/` solo en `Borrador`; una `Emitida` o `Cancelada` → `400 {"estatus": ...}` (su CxC y póliza quedan intactas). Un Borrador con CFDI tampoco se elimina.
   - `POST /facturas/{id}/timbrar/` timbra el CFDI con Facturama (ver [timbrar una factura](#timbrar-una-factura-del-erp-post-facturasidtimbrar)).
   - Toda factura activa no cancelada (también Borrador) aparta sus piezas; cancelarla o eliminarla las libera. Un pedido con una factura registrada solo por monto (`registrar-pendiente-cobro`) ya no admite facturas por piezas.
   - Fuera de alcance por ahora: flete, servicios extra y descuento global del pedido (las facturas por piezas solo cubren piezas).
   - `GET /facturas/{id}/desglose/` → la factura completa para consulta: `emisor`, `receptor` (datos fiscales del pedido, o del cliente si faltan), `pedido` (forma/método de pago, uso CFDI), `moneda`, `conceptos[]` por producto (claves SAT de producto y unidad, color, totales) con `tallas[]` (piezas, precio, IVA, y lo pedido/pendiente de esa talla; de chica a grande y lo facturado sin talla al final, #1828), `importes`, `avance_pedido` (piezas pedidas/facturadas/pendientes), `parcialidades[]` (todas las facturas del pedido, `es_esta_factura`), `cobranza[]` (CxC) y `notas_credito[]`. Mismo alcance por empresa que el resto: la de otra empresa responde 404.
   - `GET /facturas/` (y `GET /facturas/onboarding/` sin `?pedido=`) → listado ligero para la tabla, sin renglones ni paginación: `id`, `folio`, `estatus`, `activo`, `fecha_emision`, `fecha_vencimiento`, `pedido`, `pedido_folio`, `cliente`, `cliente_nombre`, `vendedor`, `vendedor_nombre` (el de la cotización del pedido; si no hay —factura por monto, sin pedido, pedido directo o cotización sin vendedor— el asignado al cliente de la factura en `Cliente.vendedores`, el de menor id. Candado de empresa (EC-1014): el pedido debe ser de la empresa de la factura, y una cotización o un cliente de **otra** empresa no cuentan; sin empresa (`null`) sí cuentan. `null` si ninguna de las dos rutas da un vendedor, por falta de vendedor o por el candado), `cantidad` (piezas facturadas), `precio_unitario` (sin IVA; `null` si la factura tiene piezas con distintos precios), `subtotal`, `impuestos`, `total`, `moneda`, `moneda_nombre`, `cfdi_uuid`, `cfdi_cancelacion_solicitada` (cancelación pedida, falta que el receptor la acepte; vuelve a `false` cuando el SAT la cancela o el receptor la rechaza, #633), `cfdi_cancelacion_motivo` (motivo SAT `"02"`/`"03"` de la última solicitud de cancelación, EC-806), `cfdi_cancelado` (CFDI cancelado ante el SAT), `cfdi_pendiente` (Facturama no confirmó el timbrado). Filtros, en el servidor: `cliente`, `vendedor` (EC-1016), `estatus` (`Borrador`/`Emitida`/`Cancelada`, exacto), `folio`, `moneda`, `pedido`, `saldo_pendiente`, `fecha_desde`/`fecha_hasta` (alias `fecha_inicio`/`fecha_fin`, sobre `fecha_emision`) y `ordering`; los casos de `400` están en "Query params realmente soportados". Los renglones están en `GET /facturas/{id}/` y en `desglose/`. **Incluye las facturas eliminadas** (baja lógica): `activo: false` las identifica; `desglose/` también trae `activo`.
2. **Facturación manual o saldo pendiente**: usa `POST /facturas/registrar-pendiente-cobro/`.
3. **No intentes crear movimientos bancarios para cobros/pagos desde frontend** si ya estás usando cobros o pagos aplicados; el backend los genera.
4. **Usa los detalles** de `cuentas-por-cobrar/{id}` para mostrar factura ligada y pólizas relacionadas sin armar joins en frontend.
5. **Usa `cuentas-bancarias/{id}/resumen/`** para cards rápidas de cuenta bancaria.

### Historial de correcciones - alta de líneas hijas en finanzas

**Corregido.** `polizas`, `cobros`, `pagos`, `notas-credito`, `facturas-proveedor` no dejaban crear renglones. Causas:

- **Póliza / Nota de crédito / Factura de proveedor**: el arreglo de detalles era `read_only=True` en el encabezado → 201 sin líneas. Fix: escribible solo en `create`.
- **Cobro / Pago**: el detalle exigía la FK del padre (`cobro`/`pago`), que aún no existe al validar → 400/500. Fix: esa FK ahora es read-only en el detalle.
- Multi-tenant: cada línea se valida contra la empresa del documento padre, incluso para superuser.

**Fuera de alcance** (decisiones de negocio pendientes, no bugs): edición de líneas, CxP automática en factura de proveedor, reversión de CxC al cancelar nota de crédito, validación de cuadre al crear póliza (sigue siendo solo al contabilizar). Detalle en [DOCS/negocio/bloqueo-lineas-hijas-finanzas.md](../negocio/bloqueo-lineas-hijas-finanzas.md).

---

## 💰 Finanzas - Servicios extras en la factura (#744)

Los servicios extras del pedido (`PedidoServicioExtra` con `visible_en_factura=true`: envío, bordado, etc.) se facturan como conceptos propios, **completos y una sola vez**. El usuario elige en qué parcialidad va cada uno.

- **`GET /api/v1/finanzas/facturas/onboarding/?pedido={id}`** suma `servicios_extras`: `[{ pedido_servicio_extra, nombre, cantidad, precio_unitario, importe, sat_prodserv, sat_unidad, facturado, facturado_en }]`. `importe` = `precio_unitario` × `cantidad`; `facturado_en` es el folio de la factura que ya lo tomó (Borrador incluido; las canceladas lo liberan).
- **`POST /api/v1/finanzas/facturas/onboarding/`** acepta `servicios_extras: [ids]`. `factura_detalles` puede ir vacío si van servicios (factura solo de servicios). Cada servicio es un renglón de `factura_detalles` con `pedido_servicio_extra` y `producto`/`pedido_detalle`/`pedido_detalle_talla` en `null`; `producto_nombre` trae el nombre del servicio. IVA del pedido.
  - `400 servicios_extras`: no es del pedido, no es visible, viene repetido, ya está en otra factura o tiene importe 0.
- **`GET /facturas/{id}/desglose/`** trae `servicios_extras` aparte de `conceptos` (piezas); `importes.total_piezas` cuenta solo prendas.
- **CFDI**: concepto con el `nombre` del servicio y sus claves SAT; sin claves, `78101802` / `E48` (Unidad de servicio).
- **Claves SAT del servicio**: `servicios_extras[].sat_prodserv` / `sat_unidad` (ids de `/catalogos-sat/`) opcionales al guardar el pedido.
- Un servicio en factura vigente no cambia `monto`/`cantidad` ni se oculta, y uno que ya se facturó no se elimina: `400 servicios_extras`.
- Los servicios no mueven inventario ni cuentan como piezas en el listado de facturas ni en la trazabilidad.

---

## 💰 Finanzas - Registrar Factura Pendiente por Cobrar

**Base URL**: `/api/v1/finanzas/`

Endpoint directo para registrar una factura manual pendiente de cobro para un cliente y crear automáticamente su cuenta por cobrar y su póliza contable con detalle.

### 1) Registrar factura pendiente

- **Endpoint**: `POST /api/v1/finanzas/facturas/registrar-pendiente-cobro/`
- **Uso**: el frontend envía la información base de la factura; el backend valida, genera la factura y deja creada la cuenta por cobrar.

**Body (ejemplo)**

```json
{
  "cliente": 15,
  "moneda": 1,
  "pedido": null,
  "folio": "FAC-PEND-001",
  "fecha_vencimiento": "2026-07-31",
  "subtotal": "1000.00",
  "descuento": "0.00",
  "impuestos": "160.00",
  "total": "1160.00",
  "referencia": "PENDIENTE-JULIO",
  "observaciones": "Factura pendiente por cobrar registrada manualmente"
}
```

**Campos**

- `cliente`: obligatorio, debe pertenecer a la empresa del usuario.
- `moneda`: obligatorio, debe estar activa y disponible para la empresa.
- `tipo_cambio`: pesos por unidad (`> 0`). **Obligatorio si la moneda no es MXN**, si no `400 {"tipo_cambio": [...]}` (#668). En MXN no se guarda, pero si se manda debe ser válido (`> 0`, hasta 6 decimales), igual que en `PATCH`; lo más simple es no mandarlo (#676).
- `pedido`: opcional; si se envía, debe pertenecer a la empresa, coincidir con el mismo cliente y moneda y no estar CANCELADO (`400 {"pedido": [...]}`, como `desde-pedido/`; EC-1115).
- `folio`: opcional; si no se envía, el backend toma el siguiente de la serie de facturas activa de la sucursal por defecto del usuario (no la del pedido, ver #1798) y la factura guarda esa serie en `serie_folio` (como las altas por piezas, #341); con `folio` capturado no se consume serie y `serie_folio` queda `null`. Sin `folio` y sin serie de facturas activa, o con su rango agotado: `400 {"serie_folio": [...]}` con el motivo, sin guardar nada (EC-1115; antes, 500). El folio se consume dentro de la misma transacción del alta: si el alta falla, el consecutivo no se pierde. El generado salta los folios de otras facturas activas de la empresa (#1904, ver «Folio sin repetir en la empresa»). El capturado se revisa dentro de esa transacción, con el candado de folios de factura de la empresa: de dos altas simultáneas con el mismo `folio`, la segunda espera a la primera y responde `400 {"folio": "Ya existe una factura activa con ese folio."}` (antes podían pasar las dos).
- `fecha_vencimiento`: opcional.
- `subtotal`: obligatorio.
- `descuento`: opcional, default `0.00`.
- `impuestos`: opcional, default `0.00`.
- `total`: obligatorio y debe cumplir `subtotal - descuento + impuestos`.
- `referencia`: opcional.
- `observaciones`: opcional.

**Respuesta exitosa (201 Created)**

```json
{
  "factura": {
    "id": 48,
    "folio": "FAC-PEND-001",
    "estatus": "Emitida",
    "cliente": 15,
    "moneda": 1,
    "pedido": null,
    "subtotal": "1000.00",
    "descuento": "0.00",
    "impuestos": "160.00",
    "total": "1160.00",
    "fecha_vencimiento": "2026-07-31"
  },
  "cuenta_por_cobrar": {
    "id": 22,
    "estatus": "Pendiente",
    "saldo": "1160.00",
    "referencia": "PENDIENTE-JULIO",
    "fecha_vencimiento": "2026-07-31"
  },
  "poliza": {
    "id": 9,
    "folio": "POL-000009",
    "tipo": "Ingreso",
    "estatus": "Activo",
    "detalles": 3
  }
}
```

**Errores comunes (400)**

- `cliente`: cliente no encontrado o sin acceso.
- `moneda`: moneda no encontrada o sin acceso.
- `pedido`: pedido no encontrado, o no corresponde al cliente o moneda enviados.
- `folio`: ya existe una factura activa con ese folio.
- `total`: el total no coincide con `subtotal - descuento + impuestos`.
- `empresa`: el usuario no tiene empresa asignada.
- `sucursal`: el usuario no tiene una sucursal disponible para registrar la factura.
- `centro_costo`: no existe un centro de costo activo para generar la póliza.
- `cuenta_contable_cxc`: no existe una cuenta contable activa de tipo `Activo`.
- `cuenta_contable_ingreso`: no existe una cuenta contable activa de tipo `Ingreso`.
- `cuenta_contable_impuesto`: no existe una cuenta contable activa de tipo `Pasivo` cuando la factura incluye impuestos.

**Notas para Frontend (Next.js)**

- No es necesario enviar `empresa` ni `sucursal`; el backend las resuelve con el contexto del usuario autenticado.
- Si el frontend no quiere manejar folios manuales, puede enviar `folio` vacío y el backend lo genera.
- Este endpoint registra la factura con estatus `Emitida`, la cuenta por cobrar con estatus `Pendiente` y la póliza contable en la misma transacción.
- **Reintento seguro (#1822):** `Idempotency-Key` opcional (UUID), como en `onboarding/`. Misma clave y mismo body → `201` con `{factura, cuenta_por_cobrar, poliza}` de la primera, en su estado actual, sin otra factura, CxC ni póliza. Mismo manejo de errores que «Compras - Reintentos seguros» (`idempotency_mismatch`, `idempotency_key_invalid`, `409 operacion_concurrente`). `desde-pedido/` también lo acepta: el reintento responde `201` con la factura creada en vez de `400 {"pedido": "no tiene piezas pendientes"}`. Cada alta tiene su propia clave (`finanzas.facturas.registrar-pendiente-cobro`, `finanzas.facturas.desde-pedido`; `onboarding/` conserva `finanzas.facturas`).
- `total` admite ±0.01 contra `subtotal - descuento + impuestos`; con ese centavo la póliza cuadra igual: el ingreso se queda con el redondeo (total - impuestos).
- La póliza genera trazabilidad mínima para contabilidad: cargo a cuenta por cobrar, abono a ingreso neto y abono a impuestos cuando aplique.

### 2) Consultar cuentas por cobrar

- **Endpoint**: `GET /api/v1/finanzas/cuentas-por-cobrar/`
- **Detalle**: `GET /api/v1/finanzas/cuentas-por-cobrar/{id}/`

**Query Params (opcionales)**

- `cliente` o `cliente_id`: filtra por el cliente de la CxC.
- `vendedor`: filtra por el `vendedor` que muestra el listado (EC-1016). Solo aplica al listado.
- `estatus`: filtra por estatus exacto (`Pendiente`, `Parcial`, `Pagada`, `Cancelada`).
- `saldo_pendiente=true`: devuelve solo registros con `saldo > 0`, sin las canceladas.
- `vencidas=true`: devuelve solo cuentas vencidas con saldo pendiente, sin las canceladas.
- `fecha_inicio` y `fecha_fin` (alias `fecha_desde` y `fecha_hasta`): rango de `fecha_emision`, con ambos extremos incluidos.

Los demás filtros y los casos de `400` están en "Query params realmente soportados".

**Ejemplo**

`GET /api/v1/finanzas/cuentas-por-cobrar/?saldo_pendiente=true&vencidas=true`

**Respuesta de listado (200 OK)**

```json
[
  {
    "id": 22,
    "cliente": 15,
    "cliente_nombre": "Cliente Demo",
    "factura_id": 48,
    "factura_folio": "FAC-PEND-001",
    "moneda_id": 1,
    "moneda_codigo": "MXN",
    "fecha_emision": "2026-07-14",
    "fecha_vencimiento": "2026-07-31",
    "total": "1160.00",
    "saldo": "1160.00",
    "estatus": "Pendiente",
    "referencia": "PENDIENTE-JULIO",
    "fecha_ultimo_pago": null,
    "observaciones": "Factura pendiente por cobrar registrada manualmente",
    "created_at": "2026-07-14T18:10:00Z",
    "updated_at": "2026-07-14T18:10:00Z"
  }
]
```

Desde EC-1014 el listado trae además los campos de su factura: ver "Campos de relaciones en los listados de Finanzas".

**Respuesta de detalle (200 OK)**

```json
{
  "id": 22,
  "cliente": 15,
  "cliente_nombre": "Cliente Demo",
  "factura_id": 48,
  "factura_folio": "FAC-PEND-001",
  "moneda_id": 1,
  "moneda_codigo": "MXN",
  "fecha_emision": "2026-07-14",
  "fecha_vencimiento": "2026-07-31",
  "total": "1160.00",
  "saldo": "660.00",
  "total_pagado": "500.00",
  "estatus": "Parcial",
  "referencia": "PENDIENTE-JULIO",
  "fecha_ultimo_pago": "2026-07-20",
  "observaciones": "Factura pendiente por cobrar registrada manualmente",
  "factura": {
    "id": 48,
    "folio": "FAC-PEND-001",
    "estatus": "Emitida",
    "cliente": 15,
    "cliente_nombre": "Cliente Demo",
    "moneda": 1,
    "moneda_nombre": "MXN",
    "subtotal": "1000.00",
    "descuento": "0.00",
    "impuestos": "160.00",
    "total": "1160.00",
    "factura_detalles": []
  },
  "polizas": [
    {
      "id": 9,
      "folio": "POL-000009",
      "tipo": "Ingreso",
      "fecha": "2026-07-14",
      "concepto": "Factura por cobrar FAC-PEND-001 - Cliente Demo",
      "estatus": "Activo",
      "total_cargos": "1160.00",
      "total_abonos": "1160.00",
      "detalles": [
        {
          "id": 31,
          "cuenta_contable_id": 4,
          "cuenta_contable_codigo": "105-01",
          "cuenta_contable_nombre": "Clientes",
          "centro_costo_id": 1,
          "centro_costo_nombre": "General",
          "cargo": "1160.00",
          "abono": "0.00",
          "referencia": "PENDIENTE-JULIO",
          "observaciones": "Cargo por cuenta por cobrar de factura FAC-PEND-001.",
          "orden": 1
        }
      ]
    }
  ]
}
```

**Notas**

- El backend devuelve únicamente cuentas por cobrar ligadas a facturas activas de la empresa del usuario autenticado.
- Este endpoint es solo lectura; no crea ni modifica registros.
- `polizas` llega como `[]` si el usuario no tiene `R-CONTABILIDAD` (por ejemplo, sólo `R-CONTABILIDAD-CXC`); superusuario y admin de empresa la reciben siempre (EC-746, ver *Permisos de finanzas*).
- El listado devuelve un resumen ligero.
- El detalle `GET /api/v1/finanzas/cuentas-por-cobrar/{id}/` devuelve la factura relacionada, el `total_pagado` y las pólizas asociadas a esa factura con sus partidas.

---

## 🧾 Finanzas - Fase 1 CxC: blindaje de integridad (dic 2026)

Auditoría de CxC, Fase 1 (puntos 1.1 a 1.10). Solo backend: lo que el front ya hace sigue igual. Unos casos que antes pasaban ahora responden `400` con su mensaje, y el alta de cobros trae un aviso. Pruebas en `finanzas/tests_fase1_cxc.py`.

**CxC (`PATCH /cuentas-por-cobrar/{id}/`, 1.1).**
- El `cliente` es el de su factura: uno distinto → `400 {"cliente": ["El cliente de una CxC es el de su factura; no se puede cambiar."]}`. Reenviar el actual pasa, como `total`.
- `fecha_vencimiento`, `referencia` y `observaciones` se siguen editando. Cada cambio deja un `AuditoriaEvento` (`UPDATE`, módulo `finanzas`) con el antes y el después de lo que cambió; sin cambios no hay evento.
- Solo se escriben las columnas editadas: un cobro aplicado al mismo tiempo ya no pierde el saldo ni el estatus que dejó.
- `PATCH /facturas/{id}/` con otra `fecha_vencimiento` la pasa a su CxC (si no está cancelada), auditado con `"origen": "factura F-1"`. Quién puede cambiar un vencimiento sigue pendiente (D-13).

**Movimientos bancarios (`POST /movimientos-bancarios/`, 1.2).** `estatus`, `origen`, `cobro`, `pago`, `saldo`, `fecha_aplicacion` y `activo` son de solo lectura: si llegan se ignoran, y el alta nace `Pendiente`, `Manual`, activa y sin cobro ni pago. El movimiento guarda en `saldo` el de la cuenta después de él; antes quedaba en 0.

**Cobros (1.7, 1.9 y 1.10).**
- Aplicar (alta con `estatus: "Aplicado"` o `PATCH` de un Borrador) con `fecha_cobro` posterior a hoy → `400 {"fecha_cobro": ["La fecha del cobro no puede ser posterior a hoy."]}`. Dentro del periodo de una conciliación **cerrada** de la cuenta → `400 {"fecha_cobro": ["La fecha 2026-03-15 cae en la conciliación cerrada #12 (del 2026-03-01 al 2026-03-31) de la cuenta bancaria: usa una fecha posterior o cancela primero la conciliación."]}`. No se aplica nada. Un Borrador se guarda con cualquier fecha.
- `importe_aplicado` mayor a 0 en cada línea, también al guardar un Borrador: `400 {"cobro_detalles": ["Cada importe aplicado debe ser mayor a 0."]}`. El front ya lo exige.
- El alta (`201`) trae `posibles_duplicados`: hasta 5 cobros no cancelados, que el usuario ve, con la misma cuenta bancaria, `referencia_operacion` (sin distinguir mayúsculas) y `total_cobrado`: `[{"id", "folio", "fecha_cobro", "estatus"}]`, o `[]`. **Solo avisa**: el cobro ya quedó registrado. Sin `referencia_operacion`, siempre `[]`. Una consulta.

**Pólizas (`POST /polizas/{id}/cancelar/`, 1.8).** Solo cancela pólizas manuales. La de un documento → `400 {"estatus": "Esta póliza la generó la factura F-77: se cancela cancelando ese documento, que genera su contrapóliza."}`; una contrapóliza → `400 {"estatus": "Esta contrapóliza la generó la cancelación de la factura F-77: no se cancela."}`. Es la llave de «El documento ya está cancelado.».

**Base de datos (1.9, migración `finanzas.0064`).** CHECK `0 ≤ saldo ≤ total` en la CxC, `importe_aplicado > 0` y una sola línea por CxC en cada cobro. `CuentaPorCobrar.empresa` pasa de `CASCADE` a `PROTECT`. La migración revisa los datos antes: si alguna fila no cumple, se detiene con la lista y no cambia nada (correr antes `diagnosticar_finanzas`).

**Admin de Django (1.3).** Cobros y notas de crédito: estatus, CFDI/REP y cancelación de solo lectura; fuera de Borrador, también lo que ya movió saldos (importes, fechas, cuenta, cliente, folio). Las líneas solo se editan en Borrador y un cobro nuevo nace en Borrador. Liberar un REP pendiente sin UUID se puede y queda auditado.

**Facturama (1.5 y 1.6).** En «Finanzas - Facturama (CFDI)»: `GET /facturama/estado/`, la configuración que falla cerrada en producción, el retiro de `POST /facturama/cfdi/` y las descargas solo `issued` de documentos visibles.

**Diagnóstico (1.4).** `python manage.py diagnosticar_finanzas` (solo lectura) suma: facturas emitidas sin timbrar (empresa de Facturama), borradores timbrados, cobros PPD sin REP con su antigüedad, REP desalineados, CxC con un cliente distinto al de su factura, saldo bancario contra movimientos, líneas contra `total_cobrado` y lo que impediría las restricciones de 1.9.

---

## 🧾 Finanzas - Facturama (CFDI)

**Base URL**: `/api/v1/finanzas/facturama/`

Estos endpoints hablan **directo** con Facturama: no leen ni escriben tablas del ERP. Hay **una sola cuenta** de Facturama (un emisor), con credenciales en variables de entorno.

> ⚠️ Si `FACTURAMA_BASE_URL` apunta a producción, cada timbrado genera un CFDI fiscal real.

> **Falla cerrada en producción (Fase 1 CxC, 1.5).** En el servidor de producción (`VERCEL_ENV=production` o `ENVIRONMENT=production`) no se llama a Facturama si `FACTURAMA_BASE_URL` no es `https://api.facturama.mx` (salvo `FACTURAMA_PERMITIR_SANDBOX=true`, p. ej. un piloto) o si faltan `FACTURAMA_USERNAME`/`FACTURAMA_PASSWORD`. Ver `GET /facturama/estado/` abajo y el checklist de salida a producción en `DOCS/integraciones/facturama.md`.

### Quién puede usarlos

| Usuario | Acceso |
| --- | --- |
| Superusuario | ✅ Siempre |
| Admin de la empresa dueña de la cuenta | ✅ |
| Usuario de la empresa dueña con la clave `R-FIN-FACTURAMA` (por rol o GRANT) | ✅ |
| Usuario de la empresa dueña sin la clave | ❌ `403` |
| Cualquier usuario (incluido admin) de otra empresa | ❌ `403` |

- La empresa dueña se configura con la variable de entorno **`FACTURAMA_EMPRESA_CODIGO`** (= `Empresa.codigo`).
- **Si la variable no está definida, solo el superusuario entra** (falla cerrado). Defínela en Vercel antes de usar estos endpoints.
- La clave `R-FIN-FACTURAMA` **no existe sola**: el catálogo de permisos vive en la BD, así que hay que darla de alta en `seguridad.Permiso` y asignarla a un rol.
- La respuesta es `403` (no `404`) porque no hay registro por empresa que esconder: lo que se protege es la cuenta completa.
- Implementación: `finanzas/services/facturama/acceso.py` + permiso `PuedeUsarFacturama` en los dos ViewSets. Pruebas en `finanzas.tests.FacturamaAccesoTests`.

### Endpoints

| Método | Ruta | Qué hace en Facturama |
| --- | --- | --- |
| `GET` | `/facturama/productos/` | Lista el catálogo de productos. Los query params se reenvían tal cual. |
| `GET` | `/facturama/productos/{id}/` | Detalle de un producto. |
| `POST` | `/facturama/productos/` | Alta de producto (ver detalle 1). |
| `PUT` | `/facturama/productos/{id}/` | Reemplaza un producto: exige el body **completo**. `PATCH` no existe (`405`). |
| `DELETE` | `/facturama/productos/{id}/` | Borra el producto en Facturama. |
| `GET` | `/facturama/cfdi/` | CFDI emitidos de la cuenta, **solo los de facturas, notas de crédito y REP que el usuario ve** (empresa y sucursal, como `GET /facturas/`). Acceso: superusuario, o usuario de la empresa dueña con `R-CONTABILIDAD-FACTURACION`. |
| `GET` | `/facturama/cfdi/{id}/` | Detalle de un CFDI. Uno que no es de un documento que el usuario ve → `404`. |
| `GET` | `/facturama/cfdi/{formato}/{tipo}/{id}/` | Descarga el CFDI. `formato`: `pdf`, `html`, `xml`. `tipo`: solo `issued`; otro tipo, o un CFDI de un documento que el usuario no ve → `404`. Basta estar autenticado. |
| `GET` | `/facturama/cfdi/acuse/{formato}/{tipo}/{id}/` | Acuse de cancelación. `formato`: `pdf`, `html`. Mismas reglas que la descarga. |
| `GET` | `/facturama/estado/` | Configuración en uso, sin secretos (ver abajo). |

`POST /facturama/cfdi/` ya no existe (`405`, Fase 1 CxC 1.6): timbraba sin ligar el CFDI a ningún documento del ERP. Las facturas se timbran con `POST /facturas/{id}/timbrar/`; las notas de crédito y los REP, con sus endpoints.

**Errores de Facturama** se devuelven con este formato. Si Facturama responde `4xx` se respeta su código; si responde `5xx` o no contesta, el ERP devuelve `502`:

```json
{
  "error": "FACTURAMA_API_ERROR",
  "message": "Facturama API returned an error.",
  "details": { "...": "respuesta original de Facturama" }
}
```

Otros `error` posibles: `FACTURAMA_TIMEOUT`, `FACTURAMA_CONNECTION_ERROR`, `FACTURAMA_REQUEST_ERROR`.

### Estado de la configuración (`GET /facturama/estado/`)

Fase 1 CxC (1.5). Lo que usa el cliente de Facturama, sin usuario ni contraseña. Mismo acceso que productos:

```json
{"ambiente": "produccion", "host": "api.facturama.mx", "servidor_produccion": true,
 "credenciales": true, "listo": true, "motivo": null, "bloquea": false}
```

- `ambiente`: `produccion` (`api.facturama.mx`), `sandbox` (`apisandbox.facturama.mx`) u `otro`.
- `listo: false` con su `motivo` si faltan las credenciales, o si en el servidor de producción el host no es el de producción (salvo `FACTURAMA_PERMITIR_SANDBOX=true`).
- `bloquea: true` solo en el servidor de producción: **no se llama a Facturama**. Timbrar responde `400` («Facturama rechazó el CFDI: <motivo>») y libera la reserva, sin dejar `cfdi_pendiente`; cancelar y `conciliar-cfdi/` responden `400` con el motivo sin tocar el documento; el passthrough, `502 {"error": "FACTURAMA_CONFIGURACION", "message": "<motivo>"}`. Fuera de producción solo informa.

### Timbrar una factura del ERP (`POST /facturas/{id}/timbrar/`)

> ⚠️ Cada llamada genera un CFDI **real** si `FACTURAMA_BASE_URL` apunta a producción (`api.facturama.mx`). En sandbox (`apisandbox.facturama.mx`) no tiene efecto fiscal.

Acción aparte de `emitir`: timbra el CFDI 4.0 de ingreso y guarda `cfdi_uuid`, `facturama_id`, `cfdi_fecha_timbrado` (solo lectura). No cambia estatus, CxC ni póliza. Exige `E-FIN-FACTURAS`; solo la empresa de `FACTURAMA_EMPRESA_CODIGO` timbra; otra empresa → `404`.

Errores (`400`, cada clave trae una **lista** de mensajes):

| Caso | Respuesta |
| --- | --- |
| Faltan datos fiscales (todos juntos) | `{"cfdi": ["No se puede timbrar. ..."]}` |
| Facturama rechazó (4xx) | `{"cfdi": ["Facturama rechazó el CFDI: ..."]}` |
| Ya timbrada | `{"cfdi": ["La factura ya está timbrada (UUID ...)."]}` |
| Sin respuesta de Facturama (timeout/5xx) | `{"cfdi": ["Facturama no confirmó el CFDI ..."]}` y `cfdi_pendiente=true`: no se reintenta; usar `conciliar-cfdi/` (abajo) |
| Factura inactiva o cancelada | `{"estatus": ["Solo se timbra una factura activa y no cancelada."]}` |
| Empresa que no es dueña de la cuenta | `{"cfdi": ["Solo la empresa dueña de la cuenta de Facturama puede timbrar."]}` |

- Datos que usa: `Sucursal.cp`, receptor del pedido (respaldo en `Cliente`), forma/método de pago del pedido (PPD → forma `99`), un concepto por renglón con `sat_prodserv`/`sat_unidad` del producto e IVA del renglón, `Factura.folio` y `serie_folio.serie`.
- **Moneda distinta de MXN (EC-581):** la factura necesita `tipo_cambio` (pesos por unidad). Se captura con `PATCH /facturas/{id}/ {"tipo_cambio": "18.25"}` **solo en Borrador y antes de timbrar** (`> 0`; emitida o timbrada → `400 {"tipo_cambio": [...]}`, #669). En MXN no aplica: se ignora y queda `null`. Sin él, `emitir` responde `400 {"tipo_cambio": ["La factura está en USD: captura su tipo de cambio antes de emitirla."]}` y `timbrar` (factura o nota) responde `400` con el resumen en `cfdi` y el detalle también en `tipo_cambio`. `registrar-pendiente-cobro/` lo exige desde el alta (#668). El CFDI de la factura y el de sus notas de crédito van con `Currency` y `CurrencyExchangeRate` (el de la factura). Las pólizas de factura, nota de crédito y cobro se registran en pesos (importe × tipo de cambio; el cobro con el suyo). La diferencia cambiaria entre factura y cobro aún no se contabiliza.
- **Conciliar un timbrado sin confirmar (#758):** `POST /facturas/{id}/conciliar-cfdi/` o `POST /notas-credito/{id}/conciliar-cfdi/`, solo si `cfdi_pendiente=true`. Busca el CFDI en Facturama (por `facturama_id`, o por RFC del cliente + folio + total) y responde `200 {"resultado": ..., "aviso": ..., "factura"|"nota_credito": {...}}`:
  - `"timbrado"`: el CFDI existe; ya trae `cfdi_uuid` y `cfdi_pendiente=false`. Listo.
  - `"liberado"`: el CFDI no existe; `cfdi_pendiente=false` y sin UUID. Ya se puede volver a `timbrar/` o cancelar. Solo se libera si la búsqueda revisó todo el listado de Facturama.
  - `aviso` (texto o `null`): con `"timbrado"` sobre una factura cancelada o eliminada, o una nota cancelada, el CFDI quedó **vigente ante el SAT**: mostrar el aviso (factura → volver a `cancelar/`; nota → cancelarlo en Facturama) (#902).
  - `400 cfdi` (no se toca nada):
    - no hay pendiente (`"No hay un timbrado sin confirmar que conciliar."`);
    - la reserva tiene menos de ~1 min (`"El timbrado es muy reciente…"`; se mide desde la reserva, no desde la última edición, #901);
    - Facturama no respondió (reintentar) o devolvió datos inesperados (#903);
    - hay varios CFDIs iguales, o el cliente tiene más de 300 CFDIs en el periodo y no se pudo confirmar (#900): revisar en Facturama;
    - la factura no tiene folio (`"Sin folio no se puede buscar el CFDI en Facturama; revísalo ahí."`);
    - otra operación lo resolvió al mismo tiempo (`"Otra operación ya resolvió el timbrado; recarga."`);
    - la empresa no es dueña de la cuenta de Facturama.
  - `cancelar/` de una factura o nota con `cfdi_pendiente` responde `400 {"cfdi": "Hay un timbrado sin confirmar: usa conciliar-cfdi/ …"}` (#904).
  - Exige `E-FIN-FACTURAS` (sin él → `403`). En Next.js: mostrar el botón "Conciliar con Facturama" solo cuando `cfdi_pendiente` sea `true`.
- Cancelar (`POST /facturas/{id}/cancelar/`) de una timbrada cancela primero el CFDI ante el SAT y guarda `cfdi_cancelado`; si no queda `canceled` → `400 {"cfdi": [...]}` y la factura no se toca.
  - **Documentos relacionados (auditoría 14 dic 2026, caso F-00119):** con cobros aplicados, un REP vigente (o con timbrado o cancelación sin confirmar) o notas de crédito vigentes, responde `400 {"estatus": ["La factura tiene documentos vigentes que dependen de ella; antes de cancelarla: 1) … 2) …"]}` **antes de llamar al SAT**, con los pasos en orden: cancelar el REP ante el SAT («Cancelar REP» del cobro), cancelar los cobros (su importe regresa a la CxC con su contrapóliza), cancelar las notas de crédito (también su CFDI) y al final la factura. El SAT no cancela un CFDI con REP o notas relacionadas vigentes, y el ERP no convierte lo cobrado en saldo a favor (decisión pendiente de contabilidad). Se revisa otra vez con la factura bloqueada, así que un cobro aplicado al mismo tiempo también lo detiene.
  - **Motivo SAT (EC-806):** `motivo_sat` en el body, `"02"` (comprobante emitido con errores sin relación) o `"03"` (no se llevó a cabo la operación). Es obligatorio solo cuando la llamada va a cancelar un CFDI ante el SAT (timbrada y sin `cfdi_cancelado`), sin valor por defecto; faltante → `400 {"motivo_sat": [...]}`. Un valor fuera de esos dos → `400 {"motivo_sat"}` siempre. El 01 (requiere UUID de sustitución) y el 04 (factura global) no se ofrecen: nunca se manda `uuidReplacement`.
  - `motivo` sigue siendo la nota interna opcional (va a `observaciones`, no al SAT). En una factura ya `Cancelada` con CFDI vigente ahora también se guarda, como `"CFDI cancelado ante el SAT: <motivo>"`, cuando el SAT la cancela.
  - El motivo usado queda en `cfdi_cancelacion_motivo` (retrieve y listado). Mientras `cfdi_cancelacion_solicitada` es `true`, o tras un intento sin respuesta de Facturama, el reintento reenvía ese motivo: sin `motivo_sat` se reusa y uno distinto → `400 {"motivo_sat"}`. Una solicitud marcada sin motivo guardado (código previo a EC-806) cuenta como `"02"`. Si el receptor rechaza (`cfdi_cancelacion_solicitada` vuelve a `false`) o Facturama rechaza con 4xx, se puede pedir con otro.
  - Reserva (como el timbrado, `_timbrar`): antes de llamar a Facturama se guardan el motivo y `cfdi_cancelacion_en_curso_desde` en una transacción corta con la factura bloqueada; Facturama va fuera de toda transacción y una respuesta definitiva (`canceled`, `pending`/`requested`, otro estatus o 4xx) limpia la reserva. Otra cancelación de la misma factura dentro de la ventana de `conciliar-cfdi/` (timeout de Facturama + 30 s) → `400 {"cfdi": "Hay una cancelación del CFDI ante el SAT en curso; espera un minuto y vuelve a intentar."}`. Si Facturama no responde (timeout, red, 408, 5xx) la reserva se queda: `400 {"cfdi": "… no se sabe si se canceló. Vuelve a intentar en un minuto con el mismo motivo (NN)."}`. `cfdi_cancelacion_en_curso_desde` sale de solo lectura en el retrieve. Un rechazo 4xx tras un intento sin respuesta (p. ej. "ya cancelado") consulta el CFDI con `GET /cfdi/{id}?type=issued` (fuera del bloqueo): si su `Status` es `canceled`, se guarda como cualquier cancelación (`cfdi_cancelado`, se libera la reserva y la factura sigue a cancelarse en el ERP); con `active`, otro valor o si la consulta falla, la reserva vieja se queda y el motivo sigue fijo. `active` nunca libera: una cancelación pendiente de aceptar también se lee `active`. Si otra petición ya registró el CFDI cancelado, el 4xx libera la reserva sin consultar. Caso que queda: si el receptor rechazó la cancelación de un intento sin respuesta, la factura sigue reservada (la consulta dice `active`) hasta un reintento que reciba una respuesta del SAT. Un 4xx sobre una reserva nueva la libera y no consulta nada. Cada petición solo escribe sobre su propia reserva: una respuesta que llega cuando otra petición ya reservó no toca reserva ni motivo; si fue `canceled` se guarda la cancelación y si fue `pending` se marca `cfdi_cancelacion_solicitada`, y cualquier otra respuesta la resuelve la petición vigente. Mientras hay reserva, emitir una nota de crédito o timbrar un REP sobre la factura responde lo mismo que con la cancelación solicitada ("está cancelada o su cancelación está en proceso").
  - Una factura con `cfdi_uuid` pero sin `facturama_id` no se da por cancelada: `400 {"cfdi": "La factura tiene CFDI (UUID …) pero no su id de Facturama: no se puede cancelar desde aquí. Revísalo en Facturama."}`, sin tocar la factura.
- REP: `POST /cobros/{id}/timbrar-rep/` (facturas PPD timbradas; errores bajo `rep`). PPD es el `metodo_pago` del pedido de la factura con la regla de `pedido_de_la_factura` (EC-1107): un pedido de otra empresa que la factura no cuenta, igual que en `factura_metodo_pago` y `facturas_ppd` de la lectura del cobro.
- Editar líneas (EC-541): `PATCH /cobros/{id}/` con `cobro_detalles: [{cxc, importe_aplicado}]` **reemplaza todas** las líneas, solo si el cobro es `Borrador` (Aplicado/Cancelado → `400`). Sin la llave `cobro_detalles` no se tocan. Se puede mandar junto con `estatus: "Aplicado"` para aplicar en la misma llamada. El folio se asigna al aplicar, no en Borrador (#644).
- Cancelar REP: `POST /cobros/{id}/cancelar-rep/` cancela el REP ante el SAT y limpia `rep_uuid`, `rep_facturama_id`, `rep_fecha_timbrado` y `rep_pendiente`, así que se puede volver a timbrar o cancelar el cobro. Body: `{"motivo_sat": "02"|"03"}`, obligatorio y sin default (EC-806; mismas reglas que en facturas: faltante o inválido → `400 {"motivo_sat"}`, y con `rep_cancelacion_solicitada` o tras un intento sin respuesta el reintento reenvía `rep_cancelacion_motivo` y rechaza otro; sin motivo guardado cuenta como `"02"`). Misma reserva que en facturas con `rep_cancelacion_en_curso_desde` (solo lectura): otra cancelación del mismo REP dentro de la ventana → `400 {"rep": "Hay una cancelación del REP ante el SAT en curso; …"}`. Si Facturama rechaza (4xx: libera una reserva nueva; con una heredada de un intento sin respuesta consulta el REP y solo `canceled` lo da por cancelado, igual que en facturas) o el SAT queda en `requested` → `400` (`rep` o `cancelacion_pendiente`); sin respuesta → `400 {"rep_incierto"}` y la reserva se queda. Con `requested` se guardan `rep_cancelacion_solicitada` y `rep_cancelacion_motivo`. Mismo permiso que timbrar-rep, más `CANCELAR-FIN-COBROS` y `motivo` (nota interna obligatoria, máx. 500): con `canceled` queda en `observaciones` como `"REP cancelado ante el SAT: <motivo>"` (#1399).
- Moneda del cobro (EC-537): `Cobro` trae `moneda` (solo lectura: siempre la de la `cuenta_bancaria`) y `tipo_cambio` (MXN por unidad, decimal de 6). En MXN el servidor lo fija en `1` y se ignora lo que mande el front; en otra moneda `tipo_cambio` es obligatorio (`> 0`) al crear, si no `400 {"tipo_cambio": [...]}`. Saldos, banco y CxC siguen en la moneda de la cuenta (que ya debe coincidir con la de la factura). El REP sale con `Currency` = moneda del cobro y, si no es MXN, `ExchangeRate` = `tipo_cambio`. Folio: `folio` (solo lectura) se asigna **al aplicar** con la serie activa `COBROS` de la sucursal de la primera factura cobrada (ej. `COB-000001`); en Borrador es `null`. Sin serie, aplicar responde `400 {"folio": ["La sucursal X no tiene serie COBROS activa: ..."]}` (#662). El folio es único por empresa: uno repetido responde `400 {"folio": [...]}` (#663). Cobros existentes: `moneda` se rellena con la de su cuenta, `tipo_cambio=1`.
- Archivos: `GET /facturas/{id}/cfdi/?formato=pdf|xml`; REP: `GET /cobros/{id}/rep/?formato=pdf|xml` (EC-539). Responde `{Content (base64), ContentType}`; sin permiso de Facturama, basta ver el cobro (otra empresa → `404`). Sin REP timbrado o formato inválido → `400 {"rep"|"formato"}`; Facturama caído → `502 {"rep"}`.
- Enviar CFDI: `POST /facturas/{id}/enviar-cfdi/` (`{"email"}` opcional → `{"enviado_a"}`; errores en `cfdi`/`email`). Con el CFDI cancelado ante el SAT → `400 {"cfdi"}` (EC-531). Si el servidor de correo falla → `400 {"email": ["No se pudo enviar el correo: el servidor de correo no respondió. El CFDI no cambió; …"]}`; el detalle técnico (antes «[Errno 111] Connection refused») va al log.
- Claves SAT: `python manage.py import_sat_prodserv <xlsx>` y `import_sat_unidades <xlsx>`.
- Claves SAT desde Facturama: `python manage.py sincronizar_catalogos_sat` agrega los regímenes, usos de CFDI, formas y métodos de pago y unidades que falten. Sin `--aplicar` solo reporta. No modifica, desactiva ni borra las claves existentes, y no incluye productos y servicios.
- Pendiente: facturas (CFDI de ingreso) solo en MXN y notas de crédito (CFDI de egreso); el REP en USD requiere facturas USD ya timbradas.

### Otras piezas que usan la cuenta de Facturama

- **Permisos de escritura de clientes (#1896):** `POST /api/v1/terceros/clientes/` exige `C-CRM-CLIENTES`; `PUT`/`PATCH /clientes/{id}/`, `E-CRM-CLIENTES`; `DELETE /clientes/{id}/`, `D-CRM-CLIENTES`; `POST /clientes/importar-csf/`, `C-CRM-CLIENTES` o `E-CRM-CLIENTES` (prellena el alta y la edición). Sin el código: `403 {"detail": "No tienes permiso para esta acción (C-CRM-CLIENTES)."}`, antes de leer el body o de buscar el cliente (también para un id de otra empresa o inexistente). Superusuario y admin de empresa pasan. La herramienta `create_cliente` del asistente de IA exige el mismo `C-CRM-CLIENTES`. Las lecturas siguen con sus `R-*` (#1020).
- **Régimen fiscal vs. RFC (#1897):** el régimen tiene que aplicar al tipo de persona del RFC (13 caracteres: física; 12: moral), según `aplica_fisica`/`aplica_moral` del catálogo. Si no: `400 {"sat_regimen_fiscal": ["El régimen fiscal 601 solo aplica a personas morales; el RFC es de persona física (13 caracteres)."]}` (en `sat_regimen_fiscal_codigo` si el régimen se mandó por código). Se revisa en el alta y cuando cambia el RFC o el régimen; un cliente que ya tenía la combinación se sigue editando en lo demás. Sin RFC, con otro largo o con un régimen sin banderas no se revisa.
- **Código postal vs. RFC (#1906):** `codigo_postal` lleva 5 dígitos, salvo con el RFC de extranjero `XEXX010101000`. Una edición (`PATCH`/`PUT`) que cambia el `rfc` sin mandar `codigo_postal` revisa el CP guardado contra el RFC nuevo: p. ej. de `XEXX010101000` con `SW1A 1AA` a un RFC nacional → `400 {"codigo_postal": ["El código postal debe tener exactamente 5 dígitos."]}`, sin guardar nada. Sin cambio de RFC (mayúsculas y espacios no cuentan), un CP heredado inválido no bloquea editar lo demás.
- **Crédito del cliente** (`dias_credito` 0-365, `limite_credito` >= 0): cambiarlos exige el permiso `E-CRM-CLIENTES-CREDITO` (superusuario y admin de empresa lo tienen). Sin él, `POST`/`PATCH` de `/api/v1/terceros/clientes/` responde `400 {"dias_credito": ...}` solo si el valor mandado difiere del actual (en alta, de 0); reenviar el mismo valor o no mandarlo no falla. La clave debe existir en el catálogo `permisos`; viaja en la lista de permisos del login.
- **Alta de cliente** (`POST /api/v1/terceros/clientes/`): después de guardar el cliente, el backend lo da de alta también en Facturama (`/Client`). **Solo** se hace para clientes de la empresa dueña de la cuenta; los de otras empresas ya no se suben.
- **Empresa y sucursal del cliente**: sin empresa activa (también el superusuario y el asistente de IA) el alta responde `400 {"empresa"}`. `sucursal` debe ser de la empresa del cliente; si no, `400 {"sucursal"}` igual que un id inexistente (#685, #686).
- **Cliente verificado (#659):** solo se sube o actualiza en Facturama si tiene todo lo que Facturama exige: `correo`, `rfc`, `razon_social` (o `nombre`), `sat_regimen_fiscal`, `sat_uso_cfdi` y `codigo_postal`. Si le falta algo se guarda igual en el ERP (sin `400 facturama`) y se sube al completarlo en un `PATCH`/`PUT`. Cada cliente trae `facturama_verificado` (`true` = completo y en Facturama, `false` = no, `null` = la empresa no usa Facturama) y `facturama_faltantes` (p. ej. `["correo"]`).
- **Alta desde Constancia de Situación Fiscal** (`POST /api/v1/terceros/clientes/importar-csf/`, `multipart/form-data`, campo `archivo` = PDF digital del SAT, máx. 5 MB): lee el PDF y responde `{"datos": {rfc, curp, razon_social, nombre, sat_regimen_fiscal (id), sat_regimen_fiscal_codigo, regimenes_fiscales, direccion_fiscal, numero_exterior, numero_interior, colonia, codigo_postal, delegacion, ciudad, estado, correo, pais}, "cliente_existente_id": id|null, "rfc_ya_registrado": bool}`. **No crea ni guarda nada** (ni el PDF): prellena el formulario y se guarda con el `POST /clientes/` de siempre. `400 {"archivo": ...}` si no es PDF, pesa de más, no trae RFC o el RFC no valida. No lee escaneos ni fotos, solo PDF con texto.
  - **Regímenes (EC-1114):** `regimenes_fiscales` es la lista de los regímenes **vigentes** de la constancia (los que no tienen Fecha Fin), en su orden: `[{id, codigo, descripcion, fecha_inicio: "AAAA-MM-DD"}]`. Un régimen vigente que no está en el catálogo SAT del ERP va con `id: null` y `codigo: null` y la descripción tal como la trae la constancia. Sin sección de regímenes, `[]`.
  - **Régimen reconocido (#1897, #1898):** un régimen lleva `id`/`codigo` solo si su descripción coincide **exacta** con el catálogo (sin acentos, mayúsculas y sin el prefijo "Régimen de las/los") **y** aplica al tipo de persona del RFC de la constancia. Una coincidencia parcial (descripción truncada o mal unida) o un régimen del otro tipo de persona va como no reconocido: `id: null`, `codigo: null` y la descripción de la constancia; así no se prellena un régimen equivocado.
  - `sat_regimen_fiscal` / `sat_regimen_fiscal_codigo` se llenan **solo si hay exactamente un régimen vigente y está en el catálogo**. Si no (ninguno, varios o uno fuera del catálogo): `sat_regimen_fiscal: null` y `sat_regimen_fiscal_codigo: ""` (nunca `null`, que el alta rechaza); el usuario elige de `regimenes_fiscales`. **Cambio de contrato:** antes, con varios regímenes, se devolvía el primero que coincidiera con el catálogo (aunque tuviera Fecha Fin); ahora vienen vacíos.
  - `razon_social` sin el régimen de capital ("SOCIEDAD ANONIMA DE CAPITAL VARIABLE" va aparte en la constancia y no se devuelve). `correo` es el primer correo válido o `""`. `ciudad` es la localidad, o el municipio si la localidad es "OTRA NO ESPECIFICADA EN EL CATALOGO"; el municipio va en `delegacion`. Los textos se recortan al largo de su campo en `Cliente`.
  - En edición, el front no debe mandar `sat_regimen_fiscal: null` sobre un cliente que ya tiene régimen: lo borraría.
  - **`rfc_ya_registrado` vs `cliente_existente_id` (EC-1114):** `cliente_existente_id` es el id del cliente activo con ese RFC **solo si el usuario lo ve** (un vendedor ve sus clientes asignados). `rfc_ya_registrado` usa la misma regla que el alta (`POST /clientes/` responde `400 {"rfc": "...RFC duplicado."}`): cualquier cliente activo de la empresa activa con ese RFC, sin contar los RFC genéricos, y nunca trae el id. Con `rfc_ya_registrado: true` y `cliente_existente_id: null`, el RFC ya es de un cliente que el usuario no ve: el alta lo rechazará.
  - Facturama: el cliente se sube con `Address.Municipality` = `delegacion` o, si está vacía, `ciudad` (antes siempre `ciudad`; los clientes ya sincronizados no tienen `delegacion` y siguen igual).
  - Facturama (#1899): `Address` lleva también `ExteriorNumber` (`numero_exterior`), `InteriorNumber` (`numero_interior`) y `Locality` = `ciudad` cuando `delegacion` trae el municipio y `ciudad` es otra (la localidad de la constancia); sin `delegacion`, `ciudad` sigue yendo como `Municipality` y no se manda `Locality`. Los vacíos no se mandan. Aplica al alta y a cada edición que sincroniza.
- **Páginas del Core** `/core/terceros/validar-rfc/` y `/core/terceros/crear-cliente/`: consultan y crean clientes en Facturama. **Solo superusuario.**

### Detalles conocidos (Facturama)

Encontrados en la revisión de seguridad de octubre 2026. El acceso ya se cerró; lo demás sigue abierto en el passthrough `/facturama/`; para facturas del ERP usa `timbrar/`.

1. **Crear/editar productos truena con `500`.** El backend manda `validated_data` tal cual a `requests`, que no sabe serializar `Decimal` (`Price`). Falla antes de llegar a Facturama. `FacturamaProductSerializer` ya trae `to_facturama_payload()`, que convierte los `Decimal`, pero la vista no lo usa. (La emisión de CFDI por el passthrough tenía el mismo error y nunca timbró; se retiró en la Fase 1 CxC.)
2. **Resuelto (Fase 1 CxC, 1.6):** el CFDI timbrado por el passthrough no quedaba ligado a ningún documento del ERP. `POST /facturama/cfdi/` ya no existe.
3. **Resuelto (Fase 1 CxC, 1.6):** la descarga aceptaba `received` y `payroll` de toda la cuenta. Ahora solo `issued`, y solo de facturas, notas de crédito y REP que el usuario ve; lo mismo el listado y el detalle.
4. **`details` reenvía la respuesta cruda de Facturama**, y los mensajes `message` están en inglés.
5. **El alta de cliente en Facturama es silenciosa.** Cualquier error (red, RFC inválido, credenciales) se ignora sin log, y no se guarda el id de Facturama, así que no hay forma de saber si el cliente se subió ni de evitar duplicados.
6. **El passthrough no cancela CFDIs**, solo descarga el acuse. La cancelación del CFDI va por `POST /facturas/{id}/cancelar/`.

---

## 🧾 Finanzas - Notas de crédito: reintentos y cancelación ante el SAT

Auditoría de Facturama del 14 dic 2026: dos altas iguales en paralelo dejaban dos notas con el mismo folio, la CxC rebajada dos veces y un `500` en HTML (Facturama regresó el mismo UUID a las dos); y una nota timbrada no se podía cancelar desde el ERP, así que su factura tampoco.

**Alta con `Idempotency-Key`** (`POST /notas-credito/`, opcional, UUID; mismas reglas y códigos `X-Error-Code` que cobros, EC-1031):
- Misma clave y mismo body → `201` con la nota ya creada en su estado actual: no crea otra ni rebaja la CxC otra vez.
- El timbrado va después de guardar la clave. Si la primera petición se cortó entre guardar y timbrar, el reintento con la misma clave timbra **esa** nota; si ya tiene `cfdi_uuid` o `cfdi_pendiente`, no vuelve a timbrar (con `cfdi_pendiente`: `conciliar-cfdi/`). **Nunca se vuelve a timbrar a ciegas.**
- Si el reintento llega mientras la primera petición todavía espera a Facturama (`cfdi_pendiente: true` desde hace menos del timeout de Facturama más 30 s), responde `201` con la nota como está y **no** genera la póliza: la primera decide (con el timbre genera la póliza; con un rechazo cancela la nota sin póliza ni contrapóliza). Para ver el resultado, `GET /notas-credito/{id}/` en un minuto. Si las dos peticiones van a timbrar a la vez, la que ya no alcanza a reservar también responde `201` con la nota como está (antes, `400` «Hay un timbrado sin confirmar»).
- Sin clave, cada `POST` es un alta (lo que la detiene es el folio, abajo): sin clave y sin folio, dos envíos iguales crean dos notas. **El front debe mandar siempre la clave.**

**Folio:**
- Un `folio` capturado no puede repetir el de otra nota de la empresa (sin distinguir mayúsculas) que no esté cancelada o que tenga CFDI → `400 {"folio": ["Ya existe una nota de crédito con el folio NC-1."]}`. Dos altas simultáneas con el mismo folio: la segunda espera a la primera y responde ese `400`. Una nota cancelada que nunca se timbró libera su folio.
- Sin `folio`, al emitir toma el siguiente de la serie de la sucursal de la factura **solo si** esa serie tiene un tipo de documento de nota de crédito (`Nota de Crédito`, `NOTA_CREDITO`, `NotaCredito`…); los folios ya ocupados se saltan. Una serie "C" con otro tipo de documento no se usa. Sin serie, la nota queda sin folio, como antes. Los folios históricos no cambian.

**UUID que ya es de otro documento:** si Facturama regresa un UUID que ya tiene otra factura, nota o REP (le llegó el mismo CFDI dos veces y devolvió el primero), la nota **no** lo guarda y se trata como un rechazo: `400 {"cfdi": ["Facturama devolvió el CFDI de egreso que ya tiene … (UUID …): este documento es un duplicado de aquel y no quedó timbrado."], "nota_credito": {"id", "estatus"}}`. La reserva se libera; la nota de un `POST` queda `Cancelada` (la CxC recupera su importe) y la de un Borrador vuelve a `Borrador` (#723/#724). Antes chocaba con el índice único y respondía `500` en HTML con la reserva puesta. Cualquier otro choque con un índice único de finanzas → `409` con `X-Error-Code: registro_duplicado` (JSON).

**`conciliar-cfdi/` genera la póliza que faltaba:** si la emisión se interrumpió esperando a Facturama y Facturama sí timbró, `conciliar-cfdi/` (`resultado: "timbrado"`) guarda el timbre y, si la nota sigue `Emitida` y la empresa contabiliza, genera su póliza (antes la nota quedaba timbrada y aplicada sin póliza). Si la póliza no se puede generar, el timbre se queda y `aviso` lo dice.

**Póliza con la nota bloqueada:** la póliza de una nota emitida se genera con la fila de la nota bloqueada y releyendo que siga `Emitida`. Cancelar la nota bloquea la misma fila: o la cancelación ve la póliza y genera su contrapóliza, o la póliza ya no se genera.

**Cancelar** (`POST /notas-credito/{id}/cancelar/`, `{"motivo": "...", "motivo_sat": "02"|"03"}`; permiso `E-FIN-FACTURAS`):

| Nota | Qué pasa |
|---|---|
| Sin CFDI (Borrador, o Emitida en una empresa sin Facturama) | Se cancela en el ERP: la CxC recupera el importe una sola vez y se genera la contrapóliza. `motivo_sat` no aplica. |
| Timbrada | Primero el SAT (Facturama, fuera de toda transacción y con reserva, como la factura). Solo con `canceled` se cancela en el ERP. `motivo_sat` obligatorio, sin default (`400 {"motivo_sat"}`). |
| SAT en `pending`/`requested` | `400 {"cancelacion_pendiente": ["El receptor debe aceptar la cancelación ante el SAT; vuelve a cancelar cuando la acepte."]}`. La nota sigue `Emitida` y aplicada; `cfdi_cancelacion_solicitada: true`. El reintento reenvía el mismo motivo. |
| Facturama no responde (timeout, 5xx) | `400 {"cfdi": ["… no se sabe si se canceló. Vuelve a intentar en un minuto con el mismo motivo (NN)."]}`; queda `cfdi_cancelacion_en_curso_desde` y el motivo fijo. Otra cancelación dentro de la ventana → `400 {"cfdi": "Hay una cancelación … en curso"}`. |
| Facturama rechaza (4xx) | `400 {"cfdi"}`; se libera la reserva y la nota no cambia. |
| Con `cfdi_pendiente` | `400 {"cfdi"}`: primero `conciliar-cfdi/`. |
| Ya `Cancelada` con su CFDI vigente (canceladas antes de esta corrección) | Solo cancela el CFDI ante el SAT; no vuelve a mover la CxC ni la póliza. Deja un evento `CANCELAR_CFDI` en auditoría. |
| Ya cancelada y con CFDI cancelado | `400` (como toda cancelación repetida). |

- Campos nuevos de solo lectura en la nota: `cfdi_cancelado`, `cfdi_cancelacion_solicitada`, `cfdi_cancelacion_motivo`, `cfdi_cancelacion_en_curso_desde`.
- Dos sesiones cancelando la misma nota: una llama a Facturama y la otra recibe el `400` de cancelación en curso; la CxC se devuelve una sola vez y hay una sola contrapóliza.
- Emitir una nota bloquea su factura (antes, solo la nota y la CxC). Si la factura se cancela al mismo tiempo, la nota espera a que termine la cancelación y responde `400 {"factura": ["La factura está cancelada o su cancelación está en proceso."]}` sin aplicarse; antes podía quedar `Emitida` sobre la factura cancelada. Si al mismo tiempo se aplica un cobro a la misma factura, una de las dos operaciones puede recibir el `409` de operación concurrente (`X-Error-Code: operacion_concurrente`): reintentar.
- **Factura con notas:** mientras una nota esté vigente (Emitida, o Cancelada con su CFDI aún vigente o con cancelación pendiente), cancelar la factura responde `400 {"estatus"}` con los pasos (ver «Cancelar» en Facturama).

## 🚫 Finanzas - Cancelaciones (motivo, permiso y auditoría)

> **Motivo en todo el ERP (#1399):** cancelar, rechazar, retener, revertir o cerrar saldo en compras, ventas, WMS, producción y finanzas responde `400 {"motivo": "El motivo admite hasta 500 caracteres (tiene N)."}` si pasa de 500 caracteres (antes se cortaba en silencio). Un solo helper: `nucleo/motivo.py`.

Toda cancelación de finanzas exige **`motivo`** (body JSON o `?motivo=` en DELETE) → `400 {"motivo": ...}` si falta o si pasa de 500 caracteres tras quitar espacios de los extremos (antes se cortaba en silencio, #1399). Repetir una cancelación da `400` (no reescribe el rastro), salvo factura, cuyo reintento ante el SAT se acepta sin tocar el motivo original.

**Permisos: se necesitan los dos.** Como toda escritura de finanzas, cancelar exige primero `E-FIN-FACTURAS` (sin él, `403` antes de leer el body); después, el `CANCELAR-FIN-*` de la tabla (`403` con la clave que falta). Superusuario y admin de empresa pasan siempre.

**Body en OpenAPI (#1399):** los `POST .../cancelar/` documentan `{"motivo"}` (factura: `{"motivo", "motivo_sat"?}`; `cancelar-rep/`: `{"motivo", "motivo_sat"}`), y los `DELETE` que cancelan el parámetro `?motivo=`.

Al cancelar quedan en el documento (solo lectura en el serializer) `motivo_cancelacion`, `fecha_cancelacion`, `cancelado_por`, un `AuditoriaEvento` (`modulo="finanzas"`, `accion="CANCELAR"`, motivo en `despues_json`) y el cambio de estatus en la bitácora (`/api/v1/auditoria/documentos/`).

**`cancelado_por_nombre` (EC-971):** junto a `cancelado_por` (el id) viaja `cancelado_por_nombre`, de solo lectura: nombre completo del usuario o, si no tiene, su correo; `null` si el documento no está cancelado (o si después se borró al usuario). Misma regla que Producción (EC-966), WMS (EC-949) y Compras (EC-926); no expone otros datos del usuario. Viene en todas las respuestas que traen `cancelado_por`: listado y detalle de nota de crédito, póliza, cobro, pago, factura de proveedor, movimiento bancario, conciliación y cuenta por pagar (#1399); detalle de factura (también anidada en el detalle de CxC) y las respuestas de sus acciones (`cancelar/`, `emitir/`, etc.). El listado de facturas no trae datos de cancelación. Sin consultas extra por fila: el usuario viaja en el mismo `select_related`.

| Documento | Endpoint (`motivo` en el body; en `DELETE`, `?motivo=`) | Permiso (además de `E-FIN-FACTURAS`) |
|---|---|---|
| Factura | `POST facturas/{id}/cancelar/` | — (basta `E-FIN-FACTURAS`) |
| Nota de crédito | `POST notas-credito/{id}/cancelar/` | — (basta `E-FIN-FACTURAS`) |
| Póliza | `POST polizas/{id}/cancelar/` | `CANCELAR-FIN-POLIZAS` |
| Cobro | `POST cobros/{id}/cancelar/`, `cancelar-rep/`, `PATCH estatus=Cancelado`, `DELETE ?motivo=` de un Aplicado | `CANCELAR-FIN-COBROS` |
| Pago | `POST pagos/{id}/cancelar/`, `PATCH estatus=Cancelado`, `DELETE ?motivo=` de un Aplicado | `CANCELAR-FIN-PAGOS` |
| Factura proveedor | `POST facturas-proveedor/{id}/cancelar/` | `CANCELAR-FIN-PAGOS` |
| Movimiento bancario | `POST movimientos-bancarios/{id}/cancelar/` o `DELETE ?motivo=` | `CANCELAR-FIN-BANCOS` |
| Conciliación | `POST conciliaciones-bancarias/{id}/cancelar/` | `CANCELAR-FIN-BANCOS` |
| Cuenta por pagar | `DELETE cuentas-por-pagar/{id}/?motivo=` con pagos ligados (la cancela) o `PUT`/`PATCH estatus=Cancelada` con `motivo` en el body (#1399) | `CANCELAR-FIN-PAGOS` |

**Cobros y pagos, peticiones simultáneas (#1950-#1952):** `PUT`/`PATCH`, `DELETE` y `cancelar/` trabajan sobre el documento bloqueado y releído. Si otra petición cambió su estatus mientras se eliminaba (por ejemplo, lo aplicó), el `DELETE` responde `409` con `X-Error-Code: operacion_concurrente` y no toca nada: recargar antes de reintentar.

Los `DELETE` de borradores (factura, póliza, cobro/pago, NC, conciliación, factura de proveedor, CxP sin pagos) no cancelan: borran y dejan `accion="BAJA"`; ahí `?motivo=` es opcional y va al evento.

**Cuenta por pagar (#1399):** ahora guarda `motivo_cancelacion`, `fecha_cancelacion`, `cancelado_por` y `cancelado_por_nombre` (solo lectura) al cancelarse por `DELETE`, por `PUT`/`PATCH estatus=Cancelada` (que ahora también exige `CANCELAR-FIN-PAGOS` y `motivo`; sin ellos, `403`/`400`) o por `POST facturas-proveedor/{id}/cancelar/` (la CxP queda con el motivo de su factura). Si la CxP se revive (factura re-registrada o `PATCH` a un estatus vivo), esos campos se vacían; el rastro sigue en su `AuditoriaEvento`.

**REP (#1399):** `POST cobros/{id}/cancelar-rep/` guarda el `motivo` en `observaciones` del cobro como `"REP cancelado ante el SAT: <motivo>"` cuando el SAT lo cancela (igual que el CFDI de una factura), además del `AuditoriaEvento` `CANCELAR_REP`.

**Factura de proveedor con pagos aplicados:** `cancelar/` responde `400` "No se puede **cancelar** una factura de proveedor cuya cuenta por pagar tiene pagos aplicados. Cancele los pagos primero." (antes decía "eliminar").

**Movimientos en una conciliación Cerrada (#1417):** cancelar un movimiento bancario (`cancelar/` o `DELETE`), o el cobro/pago que lo generó, mientras una conciliación `Cerrada` lo ampara → `400 {"conciliacion": "El movimiento bancario está en la conciliación cerrada #12 (del 2026-11-01 al 2026-11-30): cancela primero la conciliación."}`. Cancelar la conciliación lo regresa a `Pendiente`; después se cancela y se vuelve a conciliar. `POST conciliaciones-bancarias/{id}/cerrar/` de un borrador con movimientos cancelados después de prepararlo → `400 {"conciliacion": "Se cancelaron N movimiento(s) ... vuelve a prepararla antes de cerrarla."}` (antes los regresaba a `Conciliado`); `preparar/` del mismo periodo quita esas líneas y recalcula el saldo de libros.

**`tiene_pagos` en la CxP (EC-974):** el listado y el detalle de `cuentas-por-pagar/` (y las respuestas de `POST`/`PUT`/`PATCH`) traen `tiene_pagos`, booleano de solo lectura: `true` si algún pago tiene un renglón (`pago_detalles[].cxp`) hacia esa CxP, **sea cual sea el estatus del pago** (Aplicado, Borrador o Cancelado). Es la misma regla con la que decide el `DELETE cuentas-por-pagar/{id}/`: ambos salen de la misma consulta de `PagoDetalle` (`CuentaPorPagarService._linked_payment_lines`), el `DELETE` y las respuestas de escritura vía `has_linked_payments` y el listado/detalle vía `annotate_has_linked_payments`:

- `false` → el `DELETE` la borra (`204`): ofrecer «Eliminar».
- `true` → el `DELETE` la cancela en vez de borrarla: exige `?motivo=` (`400 {"motivo": ...}` sin él) y `CANCELAR-FIN-PAGOS`; ofrecer «Cancelar cuenta». Si alguno de esos pagos está **Aplicado**, el `DELETE` responde `400` hasta cancelar el pago primero; una CxP ya `Cancelada` responde `400 {"estatus": ...}`.

Sin consultas extra por fila: sale de un `EXISTS` en la misma consulta del listado.

**Campos de relaciones en los listados de Finanzas (EC-1014, EC-1016).** Todos son de solo lectura: si llegan en `POST`/`PUT`/`PATCH` se ignoran, y esas respuestas no los traen. Cada relación debe ser de la misma empresa.

| Recurso | Campos | Dónde | Cuándo son `null` |
|---|---|---|---|
| `cuentas-por-cobrar/` | `subtotal`, `descuento` (#1585: `total = subtotal - descuento + impuestos`), `impuestos`, `factura_cfdi_uuid`, `vendedor` (id), `vendedor_nombre` | solo el listado (el detalle ya trae `factura`) | Los seis, si la factura es de otra empresa que la CxC (sin empresa propia, la CxC usa la de su factura). `factura_cfdi_uuid`, además, si la factura no tiene UUID. `vendedor` y `vendedor_nombre`, con la regla de `GET /facturas/`; el cliente de respaldo es el de la factura, no el de la CxC |
| `notas-credito/` (EC-1016) | `vendedor` (id), `vendedor_nombre` | solo el listado | Con la regla de `GET /facturas/`, aplicada a la factura de la nota |
| `cuentas-por-pagar/` | `subtotal`, `descuento` (#1635: `total = subtotal - descuento + impuestos`), `impuestos`, `responsable` (id), `responsable_nombre` | listado y detalle | Los cinco, si la factura de proveedor es de otra empresa. `responsable` y `responsable_nombre`, además, con la regla de abajo |
| `facturas-proveedor/` | `responsable` (id), `responsable_nombre` | listado, detalle y las respuestas de `cancelar/` y `ajustar-maquila/` | Con la regla de abajo |
| `polizas/` | `usuario_creacion_nombre`, `origen_folio` | listado y detalle (no en `contabilizar/` ni `cancelar/`) | `usuario_creacion_nombre`, sin usuario. `origen_folio`, con la regla de abajo |

- **Importes:** `subtotal`, `descuento` e `impuestos` van como están guardados en la factura. Con descuento, `subtotal + impuestos` no da `total`: `total = subtotal - descuento + impuestos`.
- **`responsable`:** es el `usuario` de la OC de la factura, es decir, quien la creó o la editó por última vez. Es `null` si la factura es de una SM (aunque tenga OC), no tiene OC o la OC es de otra empresa. No depende de la empresa activa del usuario. Se filtra con `?responsable=` (EC-1021).
- **Nombres:** `vendedor_nombre`, `responsable_nombre` y `usuario_creacion_nombre` son el nombre completo o, si no tiene, el correo.
- **`origen_folio`:** es el `folio` de `Factura`, `FacturaProveedor`, `NotaCredito` y `Cobro`; la `referencia_operacion` de `Pago`, y la `referencia` de `MovimientoBancario`. Es `null` en pólizas manuales, si el valor está vacío, el tipo es desconocido, o el documento ya no existe o es de otra empresa. Nunca es el id. La contrapóliza automática trae el de la póliza original. Se calcula al leer, con una consulta por tipo presente en la respuesta.

Los cuatro `CANCELAR-FIN-*` se crearon con la migración `finanzas 0052` y se otorgaron a todo rol que ya tenía `E-FIN-FACTURAS` (hoy: Contabilidad): nadie pierde acceso; el admin los separa por rol. Superusuario y admin de empresa siempre pasan.

Cambios de comportamiento:
- **Factura proveedor**: `DELETE` solo en Borrador; Registrada → `400` "usa POST cancelar/". `cancelar/` deja la CxP `Cancelada` y la póliza con contrapóliza.
- **Movimiento bancario**: `DELETE` ya no borra la fila: revierte el saldo y lo deja `Cancelado` con motivo (`204`).
- Borrados de borradores (factura, póliza, pago/cobro, NC, conciliación, factura proveedor) dejan `AuditoriaEvento` `accion="BAJA"`.
- La bitácora ahora incluye `nota_credito`, `movimiento_bancario` y `conciliacion_bancaria` (también en `linea-tiempo`).

## 🚫 Producción - Cancelaciones

Toda cancelación pide `motivo` y guarda en la orden `motivo_cancelacion`, `fecha_cancelacion` y `cancelado_por`. Los tres son de solo lectura y vienen en el detalle (y en la respuesta de cancelar).

**`cancelado_por_nombre` (EC-966):** junto a `cancelado_por` (el id) viaja `cancelado_por_nombre`, de solo lectura: nombre completo del usuario o, si no tiene, su correo; `null` si la orden no está cancelada. Misma regla que WMS (EC-949) y Compras (EC-926). Viene en todas las respuestas que traen `cancelado_por`: detalle de OP (`orden-produccion/{id}/` y `onboarding/?op_id=`), detalle y listado de OB/OR/OCM y de la SM, y las respuestas de `estatus/` y `cancelar/`. Sin consultas extra: el usuario viaja en el mismo `select_related`. El listado de OP no trae datos de cancelación. La cancelación también queda en `AuditoriaEvento` y en la bitácora (`/api/v1/auditoria/documentos/?tipo=orden_produccion|orden_bordado|orden_reflejante|orden_corte_manga`, renglón `→ Cancelado`). Cancelado es terminal.

### OP — `POST /api/v1/produccion/orden-produccion/{id}/estatus/` con `{"estatus_op": 7, "motivo": "..."}`

- Permiso `D-PRODUCCION-OP`. Sin motivo → `400`.
- **Devuelve al almacén el material que consumió la OP**, neto de recálculos, a la misma existencia (almacén/ubicación) y al costo con que salió:
  - crea una ENTRADA ligada a la OP, que aparece en el kardex y en los reportes por periodo (`despues_json.cancelacion_op=true`);
  - el consumo de la OP (`consumo/`) queda en cero;
  - el evento `CAMBIO_ESTATUS` incluye `material_devuelto`.
- `400` si la OP tiene una recepción de producto terminado viva (primero se cancela en WMS) o una salida a maquila Enviada (primero se cancela la SM). El mensaje trae el folio que bloquea.
- La respuesta agrega `motivo_cancelacion`, `fecha_cancelacion`, `cancelado_por` y `cancelado_por_nombre`.
- **`DELETE /orden-produccion/{id}/` hace exactamente lo mismo**: motivo en el body o en `?motivo=` (sin motivo → `400`), con los mismos candados y la misma devolución. Ya no cancela una OP Completada (`409`).

### OB / OR / OCM — `POST /api/v1/produccion/{orden-bordado|orden-reflejante|orden-corte-manga}/{id}/cancelar/`

- Body `{"motivo": "Cliente quitó el bordado"}`. Permiso `D-PRODUCCION-OB` / `D-PRODUCCION-OR` / `D-PRODUCCION-CM`.
- `200 {"id", "folio", "estatus", "motivo_cancelacion", "fecha_cancelacion", "cancelado_por", "cancelado_por_nombre"}`. Estatus cancelado: bordado `8` (ahora con etiqueta "Cancelado"), reflejante y corte `7`.
- `400` si:
  - ya está cancelada;
  - está terminada (Finalizado/Completado) o dada de baja;
  - tiene una salida a maquila Enviada.
- No mueven inventario.
- **Cancelar por `PATCH` ya no se permite**: `estatus_bordado: 8` o `estatus_reflejante`/`estatus_corte: 7` responden `400 "Para cancelar usa POST {id}/cancelar/ con motivo."`. Una OB cancelada ya no se edita.

### Pre-orden de una OP cancelada

- Al cancelar la OP, su pre-orden (Convertida) registra el evento `op_cancelada` en `GET /pre-ordenes/{id}/historial/` (`evento_display: "OP cancelada"`, descripción con el folio y el motivo).
- La pre-orden no cambia sola. Para que el pedido vuelva a generar producción, se cancela con `POST /pre-ordenes/{id}/cancelar/`, que ya lo permite cuando su OP está cancelada; después el pedido crea una pre-orden nueva.
- **Estatus de la OP ligada (EC-968)**: el listado `GET /pre-ordenes/`, el detalle `GET /pre-ordenes/{id}/` y las respuestas de sus acciones que devuelven la pre-orden (`confirmar-existencias/`, `aceptar/`, `rechazar/`, `cancelar/` y el alta `POST /pre-ordenes/`) traen, junto a `op` y `op_folio`:
  - `op_estatus`: `OrdenProduccion.estatus_op` (entero: `1` Pendiente … `7` Cancelado);
  - `op_estatus_display`: su etiqueta (`"Cancelado"`).
  Ambos son `null` si no hay OP ligada. También los traen, con el mismo formato, el `pre_orden` del detalle del pedido (`GET /api/v1/ventas/pedidos/{id}/`; y el de `pedidos-especiales/`, que usa el mismo resumen) y cada `pre_ordenes[]` de `GET /api/v1/ventas/pedidos/{id}/documentos/`. Ofrecer "Cancelar pre-orden" en una Convertida cuando `estatus == "convertida"` y `op_estatus == 7`: es la misma regla de `cancelar/`. Sin consultas extra (la OP ya viene en la misma consulta).

### Pedidos omitidos del resurtido (EC-980)

`crear-op/` no liga a la OP los pedidos del resurtido cancelados, dados de baja o de otra sucursal (#1367); su respuesta `201` no cambia. La pre-orden lo expone en el listado, el detalle y las respuestas de sus acciones, sin consultas extra:

- `pedidos_vinculados[]` agrega `motivo_omision`: `"cancelado"`, `"dado de baja"`, `"de otra sucursal"` o `null` (se liga, o no se sabe). `id`, `folio` y `cliente_nombre` no cambian.
- `pedidos_omitidos`: lo que devolvió `crear-op/` al crear la OP en un resurtido (`[{"id", "folio", "motivo"}]`, `[]` si no omitió ninguno), guardado tal cual; `null` si no hay registro o no aplica (pre-orden de pedido). Solo tiene sentido cuando `pedidos_omitidos_fuente` no es `null`.
- `pedidos_omitidos_fuente`, de dónde sale `motivo_omision`:
  - `"vista_previa"`: resurtido abierto (Pendiente de aceptar a Lista para producir). Se calcula con el estado de hoy de cada pedido y la misma regla de `crear-op/`; al crear la OP manda lo que diga `crear-op/`.
  - `"registrada"`: se guardó al crear la OP. No se recalcula: un pedido cancelado después no aparece como omitido, y uno omitido que se reactiva sigue omitido.
  - `"sin_registro"`: se convirtió antes de que se guardara (también si después se canceló); `motivo_omision` es `null` en todos.
  - `null`: no aplica (pre-orden de pedido, resurtido rechazado o cancelado sin haberse convertido).
- El evento `op_creada` del historial (`historial/`) lista los omitidos: `"OP OP-000123. Pedidos omitidos: P-000045 (cancelado), #46 (dado de baja)."`. Si no caben en los 500 caracteres de la descripción, lista los que quepan y termina con `"y K más."`; la lista completa está en `pedidos_omitidos`.

### Alta de resurtido: productos dados de baja (#1725)

- `POST /pre-ordenes/` rechaza el renglón por `sku` o por `variante` cuya variante es de un producto dado de baja: `400 {"lineas": {"<i>": {"sku": ["Producto dado de baja."]}}}` (`"variante"` si el renglón vino por `variante`; `tallas` en vez de `lineas` si se mandó ese alias). Antes lo aceptaba y lo resurtía.
- Es la regla de `catalogo-resurtido/?skus=`, que ya dejaba esos SKU en `no_encontrados`: catálogo y alta piden variante activa de un producto activo de la empresa.
- Todo o nada: con un renglón así no se crea la pre-orden; los demás errores de renglón salen igual, por su índice.
- Sin cambio: una variante inactiva sigue respondiendo `"SKU no encontrado."` / `"Variante no encontrada."`, y el renglón por `producto` ya exigía producto activo (`"Producto no encontrado."`). Las consultas no crecen con los renglones.

### `avance` de un renglón de compra de un resurtido (#1958)

`detalles[].avance` de un renglón con `tipo_linea: "compra"` sale de **todas** sus necesidades activas, no solo de la última. Al cerrar el saldo de una OC, una necesidad se queda con lo recibido y otra nace con lo que falta; antes el renglón volvía a "Por comprar" sin OC y con 0 recibido.

- `estado`: el de lo que falta: `pendiente` (sin necesidades), `por_comprar`, `en_compra` o `recibido` (ya no falta nada).
- `cantidad_recibida`: la suma de lo recibido en todas sus OC.
- `cantidad_pendiente` (**nuevo**): lo que falta por recibir, comprado o no.
- `orden_compra` y `orden_compra_folio`: la OC más reciente del renglón, aunque lo que falta todavía no tenga una.
- Ejemplo, recibidas 4 de 10 y saldo cerrado: `{"estado": "por_comprar", "orden_compra": 1353, "orden_compra_folio": "OC-00030-2026", "cantidad_recibida": 4.0, "cantidad_pendiente": 6.0}`.
- Los renglones fabricados no cambian. Sin consultas extra.

### Orden de `detalles` de la pre-orden (#1828)

- El detalle `GET /pre-ordenes/{id}/` (y las respuestas de sus acciones que devuelven la pre-orden) trae `detalles[]` por línea (pedido, producto y color, en el orden en que se capturaron) y, dentro de cada una, tallas de chica a grande (2XCH, XCH, CH, M, G, XG, 2XG…, el orden canónico de EC-1080), como `orden_produccion_detalle` de la OP. Antes, por `id`.
- Los renglones de compra sin variante no tienen talla: se agrupan por línea del pedido (en un resurtido por `producto`, todos juntos) en el lugar donde aparece el primero.
- Solo cambia el orden de la respuesta: mismos renglones, mismos `id` y cantidades. Sin consultas extra.

### Salida a maquila — permisos por origen y proveedor de la OB

- **SM de OP:** se ven con `R-PRODUCCION-OP`. Generarlas y cancelarlas exige lo mismo que antes: departamento Producción, admin de empresa o superusuario.
- **SM de OB u OR:** se ven con `R-PRODUCCION-OB`. Se generan y cancelan con `C-PRODUCCION-OB` (que cubre OB y OR) o con el gate de producción.
- Cada usuario lista solo las SM de los orígenes que puede leer; la de otro origen da `404`. Sin el permiso de creación, la respuesta es `403`.
- `total`, `precio_unitario` e `importe` siguen requiriendo `R-PRODUCCION-COSTOS`.
- Una SM creada desde una OB guarda su `centro_confeccion` como `proveedor` de esa OB.
- Al cancelar una SM de OB, el `proveedor` de la OB queda con el `centro_confeccion` de su SM más reciente no cancelada; si no queda ninguna, `null` (bordado interno).
- El `PATCH`/`PUT` de `orden-bordado/{id}/` responde `400 {"proveedor": [...]}` si cambia `proveedor`. Mandar el mismo valor pasa.

### Salida a maquila — `POST /api/v1/produccion/salidas-maquila/{id}/cancelar/`

- **Ahora exige `{"motivo": "..."}`**: sin motivo → `400 {"motivo": "Indica el motivo de la cancelación."}`.
- Guarda `motivo_cancelacion`, `fecha_cancelacion` y `cancelado_por`, con `cancelado_por_nombre` (en el detalle, en el listado y en la respuesta de `cancelar/` de la SM) y deja `AuditoriaEvento` `produccion/CANCELAR`.
- Las reglas de siempre no cambian: solo se cancela una SM Enviada y sin recepciones.

### ⚠️ Cambios para el frontend

- `DELETE /orden-produccion/{id}/` y `POST /salidas-maquila/{id}/cancelar/` **ahora requieren motivo**; antes no lo pedían.
- Cancelar OB, OR y OCM por `PATCH` de estatus ya no se permite; se usa `POST {id}/cancelar/`.

### Bajas (`DELETE`) de OB/OR/OCM y de avances

Siguen siendo baja lógica (`activo=false`), pensadas para errores de captura. Ahora dejan `AuditoriaEvento` `produccion/BAJA` con quién, qué (folio, o las piezas del avance) y el `?motivo=` opcional.

## 🏭 Producción - Lista de Materiales (BOM)

**Base URL**: `/api/v1/produccion/`

**Paginación opcional de los listados (EC-1025)**: `orden-bordado/`, `orden-reflejante/`, `orden-corte-manga/`, `pedidos-especiales/`, `pre-ordenes/` y `salidas-maquila/` aceptan `?limit=&offset=`. Sin `limit` responden el arreglo de siempre (mismas filas, orden y campos); con él, `{count, next, previous, results}` (`limit` tope 500; `limit` u `offset` inválidos → `400`). Las acciones (`onboarding/`, `pre-ordenes/resumen-estatus/`…) no paginan. `orden-produccion/` y `variantes-produccion/` conservan su `?page=&page_size=`.

**Orden, filtros y listados estrictos (EC-1063)**: `orden-bordado/`, `orden-reflejante/`, `orden-corte-manga/`, `pre-ordenes/`, `pedidos-especiales/`, `salidas-maquila/` y `orden-produccion/`. Todo es opcional: sin los parámetros nuevos, cada listado responde lo mismo que antes (filas, orden, campos y forma).

- **`?ordering=`**: una o varias columnas separadas por coma, `-` para descendente. Solo los nombres de la lista blanca de cada listado (los ids de columna de la tabla más los de siempre que ya ordenaban); otro nombre → `400 {"ordering": ["Campo de orden inválido: … Admite: …"]}`. Un solo `-`: `--campo` también es `400` (#1782; antes pasaba la validación, DRF lo descartaba y respondía `200` con el orden por omisión). Aplica a todos los listados con `validar_ordering`: estos de Producción, movimientos y ubicaciones de Inventarios, transferencias de WMS y parcialidades de pedidos (donde `--campo` ordenaba como `-campo`). Ya no hay `500` con `get_*_display` ni filas repetidas con `detalles` (#1747). Los nulos van al final en ambas direcciones; el desempate es `-id` (`-op_id` en OP; en pedidos especiales, el orden por omisión `-fecha_confirmacion, -id`). Las columnas calculadas se calculan en la misma consulta (sin viajes extra por fila) con la misma regla que el valor de la fila. Los folios ordenan por collation: las series actuales (`{año}-OB-00000`, `P-00000-{año}`, `SM-00000`…) tienen relleno fijo y consecutivo continuo, así que salen en orden numérico; `Resurtido #id` y `Pedido #id` (sin folio) ordenan el id como número.
  - **OB / OR / OCM**: `folio_bordado` | `folio_reflejante` | `folio_ocm`, `pedido_folio`, `sucursal_nombre`, `fecha_pedido`, `fecha_vence`, `cantidad_total` (`resumen_avance.cantidad_programada`), `avance` (`resumen_avance.porcentaje_avance`; en OB por piezas), `fecha_inicio`, el estatus (`estatus_bordado` | `estatus_reflejante` | `estatus_corte`), `prioridad`, `observaciones`, `pedido__folio`, `sucursal__nombre`; además `cobertura` (`cobertura_completa`, OB y OR), `usuario_nombre` (OR y OCM) y `proveedor_nombre` (OB; sin proveedor ordena como `Interno`).
  - **Pre-órdenes**: `referencia`, `cliente_nombre`, `estatus_display`, `semaforo` (rojo, amarillo, verde y al final sin semáforo, también con `-semaforo`: verde, amarillo, rojo y sin semáforo; antes de #1783 las canceladas iban primero en descendente), `fecha_compromiso`, `fecha_estimada_material`, `materiales_faltantes`, `dias_en_estatus`, `piezas_total`, `op_folio`, `estatus`, `pedido__folio`, `op__folio_op`, `sucursal__nombre`.
  - **Pedidos especiales**: `folio`, `cliente_nombre`, `clasificacion`, `fecha_compromiso`, `piezas_total`, `siguiente_paso` (por etapa: sku, validar, material, op, producción, terminado), `pre_orden` (por etapa del estatus de la pre-orden vigente, no por su etiqueta), `sku_avance` (`tallas_con_sku / tallas_total`; sin tallas, al final), `fecha_confirmacion`, `atrasado`. `-atrasado` ya se combina (`-atrasado,folio`); solo, responde igual que antes.
  - **SM**: `folio`, `origen` (folio de la OB, OR u OP), `centro_confeccion_nombre`, `fecha_envio`, `fecha_compromiso`, `total_piezas`, `recepcion_folio` y `total`. `total` sin `R-PRODUCCION-COSTOS` → ``400 {"ordering": ["Ordenar por `total` requiere el permiso R-PRODUCCION-COSTOS."]}``. Antes el listado de SM no aplicaba `ordering` (siempre `-id`); `detalles` no se admite.
  - **OP**: `folio_op`, `pedido` (folio del pedido principal; sin él, al final), `centro_confeccion` (`Interno` sin centro), `fecha_pedido`, `fecha_vence`, `cantidad_total`, `ruta_critica` (etapas en `completo`, 0 a 4; desarrollo de producto ya no cuenta, EC-1130), `fecha_inicio`, `fecha_fin`, `estatus_op`, `prioridad`, `pedido__folio`, `sucursal__nombre`.
- **Resúmenes**: `resumen/` de OP, OB, OR, OCM, SM y pedidos especiales, y `resumen-estatus/` de pre-órdenes, aceptan los mismos filtros que su listado (con la misma regla), salvo el de estatus o pestaña (`estatus*`, `completo`, `urgente`) y los de forma (`ordering`, `limit`, `offset`, `ligero`, `page`, `page_size`); otro parámetro → `400`. `pre-ordenes/resumen/` (badges) **se retiró** (#1784; el frontend dejó de llamarlo en EC-1047): ahora cae en el detalle con un id que no existe, `404` con `C-PRODUCCION-OP` y `403` sin él. Los badges salen de `resumen-estatus/` sin filtros: "urgentes" es `total.urgentes` (la regla de `?urgente=true`, no solo el semáforo rojo) y "por validar" es `pre_ordenes` de la entrada de `por_estatus` con `estatus = pendiente_validar`.
- **Listado estricto (#1748)**: en el `list` de esos siete endpoints, un parámetro que el listado no soporta → `400 {"parametros": ["Parámetros no soportados: … Soportados: …"]}` (antes se ignoraba y la respuesta parecía filtrada). `format` siempre pasa. No aplica al detalle ni a las acciones. Admitidos: sus filtros, `search`, `ordering` y `limit`/`offset` (OB/OR/OCM además `ligero`; OP `page`, `page_size` y `kpi`, no `limit`/`offset`).
- **`?cobertura=true|false`** (OB y OR): `true` = `cobertura_completa`; `false` = no completa (parcial, cancelada o sin piezas contratadas, como el filtro "Parcial" del frontend). Otro valor → `400`. También en su `resumen/`.
- **Pre-órdenes `?origen=`**: `pedido`, `resurtido` o ambos separados por coma; otro valor → `400 {"origen": ["Origen inexistente. Válidos: pedido, resurtido."]}` en el listado y `resumen-estatus/` (#1749; antes `200 []`).
- **`pre-ordenes/catalogo-resurtido/?q=`** (EC-1130): busca (sin distinguir mayúsculas, por subcadena) en el producto (`nombre`, `codigo`, `cod_proscai`, `descripcion`), en sus variantes activas (`sku`, `cod_proscai`) y en el SKU de producción de una muestra dada de alta en catálogo (`VarianteProductoProduccion.sku` activa con `aplica_catalogo`, por su `producto_base`). Con menos de 3 caracteres solo busca en los campos del producto (sin trigramas, las variantes se recorrerían completas). Todo de la empresa del usuario; un renglón por producto aunque casen varias variantes. Las mismas consultas con o sin `q` (~10 ms con 5,900 productos; antes ~0.3 s).
- **`pre-ordenes/catalogo-resurtido/?tipo_linea=fabricado|compra`** (#1727, opcional): solo los productos con alguna línea de ese tipo, filtrados antes de contar y paginar. Antes `count` incluía productos sin variantes fabricables, que el buscador del resurtido descarta.
  - `fabricado`: alguna de sus variantes listadas tiene BOM activo con materiales (con `?skus=`, cuentan solo esas variantes). Desde EC-1130 cuenta también el BOM de una muestra dada de alta en catálogo (trae `variante_produccion` y `producto_variante`): esa muestra se resurte como fabricada y la pre-orden toma sus materiales. Una muestra sin catálogo no tiene variante de catálogo y no se puede resurtir.
  - `compra`: el producto es de compra (`es_compras` o tipo MP/COMPRAS).
  - Es la regla del `tipo_linea` de la respuesta. Las variantes de cada producto no se filtran.
  - Otro valor → `400 {"tipo_linea": ["Tipo de línea inexistente. Válidos: fabricado, compra."]}`. Sin el parámetro la respuesta no cambia, y las consultas son las mismas.
- **OP `?estatus_op=`**: uno o varios separados por coma (`1,2,3,4,6`, `5,7`); no entero o inexistente → `400 {"estatus_op": [...]}` (antes uno inexistente o negativo daba `200 []`). **`?search=`** (listado y `resumen/`): folio de la OP, folio de su pedido principal o de cualquiera de sus pedidos ligados, nombre del centro de confección.
- **OP `?fecha_inicio_desde=&fecha_inicio_hasta=&fecha_fin_desde=&fecha_fin_hasta=`** (EC-1068, listado y `resumen/`): columnas "Fecha inicio" (`fecha_inicio`, alta) y "Fecha fin" (`fecha_fin`; de solo lectura, la sella el servidor al pasar a Completado por `estatus/`) de la tabla. Misma regla que `fecha_inicio_desde`/`_hasta` de OB/OR/OCM: `YYYY-MM-DD`, por **día local** (México) e inclusivas en ambos extremos; inválida → `400 {"<param>": ["Fecha inválida; formato YYYY-MM-DD."]}`; `*_desde` posterior a `*_hasta` → `400 {"<campo>_desde": ["No puede ser posterior a `<campo>_hasta`."]}`. Las OP sin `fecha_fin` capturada quedan fuera de los filtros `fecha_fin_*`; una Completada puede no tenerla (sólo se sella cuando la OP pasa por `estatus/`; las anteriores o cerradas por otra vía pueden no traerla). Un `PATCH` con `fecha_fin` ya no la cambia (EC-1068). Se combinan con los demás filtros (`estatus_op`, `search`, `kpi`, `page`/`page_size`…); `fecha_desde`/`fecha_hasta` siguen siendo `fecha_entrega_estimada`. Sin ellos (o vacíos) la respuesta no cambia, y las consultas son las mismas.
- **SM `?op=&ob=&orden_r=&centro_confeccion=`** (listado y `resumen/`): id entero con dígitos ASCII; cualquier otro valor → `400 {"<param>": ["Debe ser un entero válido."]}`, el mensaje de los demás filtros de id (#1780). Antes `²` daba `500`, `٣` filtraba como `3` y el mensaje era "Debe ser un número entero.". Vacío o solo espacios cuenta como ausente.
- **`GET pedidos-especiales/clientes/?search=&limit=`**: opciones del filtro de cabecera "Cliente". `{"clientes": [...], "truncado": bool, "count": int}`: los `cliente_nombre` distintos y no vacíos, tal cual (el filtro `cliente_nombre` del listado es por igualdad exacta), en orden alfabético, de los pedidos especiales que ve el listado (mismo alcance y permiso `C-PRODUCCION-OP`) con sus mismos filtros salvo `cliente_nombre`: `clasificacion`, `fecha_confirmacion_mes`, `atrasado`, `completo`, `siguiente_paso`. Su `search` busca en el nombre del cliente (no es el `search` del listado). `limit` de 1 a 50 (por omisión y tope, 50); `truncado` indica que había más. `count` (#1785, campo nuevo) es cuántos nombres coinciden en total con los filtros y el `search`, para mostrar "N más". Sin `truncado` es igual a `len(clientes)` y no cuesta consulta; con `truncado`, una consulta más (`COUNT` de los nombres distintos). Otro parámetro → `400`.

### 1) Listar BOM

- **Endpoint**: `GET /api/v1/produccion/lista-material/`
- **Query Params (opcionales)**:
  - `producto_variante_id`
- **`ops_abiertas` y `ops_abiertas_otras_sucursales` (EC-1159)**: solo con `producto_variante_id`, cada BOM trae las OP abiertas que lo usan, para avisar antes de cambiar el color (`componente_variante`) de un renglón. Sin el filtro (o vacío), en el detalle, en `bulk/` y en las escrituras los campos no salen.

```json
"ops_abiertas": [{ "op_id": 46, "folio_op": "2026-OP-00046" }],
"ops_abiertas_otras_sucursales": 1
```

  - Abierta = `activo`, con al menos un renglón activo de ese BOM y en estatus Pendiente (1), Preparación (2), En producción (3), Revisión (4) o Detenido (6). No salen Completado (5) ni Cancelado (7).
  - Se busca por el BOM del renglón de la OP, no por la variante: incluye las OP de muestra, que guardan la variante de producción.
  - Ordenadas por folio, cada OP una vez; `[]` si no hay. Solo las OP de la empresa activa que el usuario puede ver, con el alcance del listado de OP (sus sucursales; superusuario y admin de empresa, todas).
  - `ops_abiertas_otras_sucursales`: cuántas OP abiertas de ese BOM hay en sucursales que el usuario no puede ver, sin id ni folio (el BOM es de toda la empresa y el cambio también las afecta). `0` si no hay, y siempre `0` para superusuario y admin de empresa. Nunca cuenta OP de otra empresa.
  - Mismo permiso que el listado. Cuesta una consulta más, fija.

### 2) Consulta masiva de BOM

- **Endpoint**: `GET /api/v1/produccion/lista-material/bulk/?producto_variante_ids=1,2,3`

### 3) Crear BOM

- **Endpoint**: `POST /api/v1/produccion/lista-material/`

```json
{
  "producto_variante": 15,
  "version": 1,
  "observaciones": "BOM inicial",
  "materia_prima_detalle": [
    {
      "componente": 101,
      "cantidad": "2.50",
      "unidad": 1,
      "desperdicio": "0.00",
      "obligatorio": true,
      "observaciones": ""
    }
  ]
}
```

### 4) Editar BOM

- **Endpoint**: `PUT /api/v1/produccion/lista-material/{bom_id}/`
- **Endpoint**: `PATCH /api/v1/produccion/lista-material/{bom_id}/`

**Notas**

- Si el request incluye `materia_prima_detalle`, el backend reemplaza el detalle actual por el nuevo arreglo enviado.
- Si en `PATCH` no se envía `materia_prima_detalle`, se conserva el detalle existente.
- **Aislamiento multi-empresa**: `empresa` es de **solo lectura** en la entrada. En el alta la fija el servidor con la empresa del usuario autenticado (superusuario incluido) y en `PUT`/`PATCH` no se reasigna; si el body la trae, se ignora. Sigue saliendo en la respuesta. Un usuario sin empresa recibe `400`.
- `producto_variante` y `variante_produccion` deben ser de la empresa del usuario: un id de otra empresa responde `400` en ese campo, con el mismo mensaje que un id inexistente.
- Lo mismo aplica a `componente` y `variante_produccion` de cada renglón de `materia_prima_detalle`, también en `/api/v1/produccion/bom-detalle/` (`400` en `materia_prima_detalle[i].componente` o en `componente`, según el endpoint).
- `cantidad` de cada renglón: 0 o más. Un negativo responde `400` en `cantidad` (`"Asegúrese de que este valor es mayor o igual a 0."`), aquí, en `/api/v1/produccion/bom-detalle/` y en `variante-onboarding`: restaba en la pre-orden y en la habilitación de la OP. Los renglones que ya estén guardados en negativo no cambian.
- **Color de la materia prima (`componente_variante`, MP fase 1)**: cada renglón (aquí, en `bom-detalle/` y en `bulk/`) acepta `componente_variante` opcional: una variante (`ProductoVariante`) del `componente`, de la empresa del usuario. Una variante de otro material, sin `componente` o de otra empresa → `400` en `componente_variante` (`materia_prima_detalle[i].componente_variante` aquí). Sale con `componente_variante_sku` y `componente_variante_color` (`null` sin color), sin consultas por renglón (una consulta más en `lista-material/` y `bom-detalle/` solo si algún renglón tiene color).
  - **Con color, la OP descuenta solo de esa variante**: si no alcanza responde `400 {"inventario": "Existencia insuficiente para SHIFON (1SF00-NEG). Requerido: …, disponible: …."}` aunque haya existencia de otro color. Sin color, como siempre: el producto o cualquiera de sus variantes. Los renglones con color descuentan primero y los sin color toman de lo que quede; sin colores en el BOM nada cambia.
  - **Variante inactiva (#1938)**: un color nuevo o cambiado en un renglón debe ser una variante activa; inactiva → `400` en `componente_variante` ("La variante … está inactiva: no se puede usar como color del material."). Un renglón que ya tenía esa variante se puede volver a guardar (`PATCH` de `bom-detalle/`, `PUT`/`PATCH` de `lista-material/` del mismo BOM).
  - Dos colores del mismo material son materiales distintos (no `Material repetido`); el mismo color dos veces sí. El alta sobre un BOM existente fusiona por material y color.
  - Con color, el material se muestra con el código de artículo de la variante (`cod_proscai` y, sin él, `sku`) y el nombre "Material - Color" (`SHIFON - NEGRO`). Sin color no cambia nada.
  - **Detalle de la OP** (`orden-produccion/onboarding/?op_id=`): `productos[].habilitacion[]` y `habilitacion_con_desperdicio[]` traen `variante` (el color; `null` sin color) y un renglón por material y color. `consumos[].detalles[]` y `consumos_resumen[]` traen `producto_variante` y `producto_variante_sku`. `consumo/` trae `producto_variante` en cada detalle.
  - **`recalcular-consumos/`**: el body no cambia (`productos` = ids de las telas); cada color de una tela elegida se recalcula con el mismo factor contra la existencia de ese color, y `cambios[]` trae `producto_variante_id`. Como en el alta, los colores se recalculan antes que el renglón sin color (#1937), y el sobrante de un renglón sin color nunca regresa a lo que consumió un renglón con color (#1939).
    - **A dónde regresa el sobrante (#1940)**: a las existencias (variante, almacén y ubicación) de las que salió, primero la última que se tomó y sin pasar de lo que la OP tomó de cada una, con o sin color. Recalcular hacia arriba y volver a lo planeado deja las existencias como tras el alta. Puede haber varios renglones de `ENTRADA` por material. Si la existencia ya no existe, se vuelve a crear; nunca va a otra. Sin movimientos que digan de dónde salió → `400 {"inventario": "No hay existencia de … donde regresar el sobrante."}`.
  - **Cancelar la OP**: la devolución del consumo se registra por material y color (#1936): `consumos_resumen[]` queda en 0 en cada renglón. Los movimientos anteriores a EC-821 no traen almacén: al cancelar y al recalcular se usa el de su ubicación (#1940; antes, cancelar esas OP no regresaba el material). Se devuelve lo neto de cada material: si un recálculo anterior a #1940 regresó a una existencia más de lo que la OP tomó de ella, ese exceso se descuenta de lo que se devuelve a las demás, empezando por la última salida.
  - **Pre-orden**: `materiales[]` trae `producto_variante_id` (un renglón por material y color, con su existencia y tránsito); las necesidades de compra nacen con esa variante. `compras/necesidades/` y `agrupadas/` la publican en `variante`, y `desde-necesidades/` crea el renglón de la OC con la variante y la descripción "Material - Color".
  - **Planeación** (capacidad y necesidades): `componente_variante_id` y `componente_variante_sku` en cada material; `limitante` trae `componente_variante_id`.

### 5) Orden de Producción (Onboarding)

- **Endpoints CRUD**:
  - `GET /api/v1/produccion/orden-produccion/` — listado
  - `POST /api/v1/produccion/orden-produccion/` — alta
  - `GET /api/v1/produccion/orden-produccion/{id}/` — detalle
    - **Nuevo**: `pedido_vinculado: {id, folio}`. Nota: `OrdenProduccion.pedido` es `nullable`; si la OP no tiene pedido, `pedido_vinculado = null`.
- **Endpoints onboarding**:
  - `GET|POST /api/v1/produccion/orden-produccion/onboarding/`
- **Regla**:
  - El frontend no necesita enviar `bom` dentro de cada detalle.
  - El backend resuelve automáticamente el BOM activo a partir de `producto_variante`.
  - El contrato para frontend se mantiene: misma URL y mismo body base para crear la OP.

### 6) Crear Orden de Producción con Consumo Automático

- **Endpoint**: `POST /api/v1/produccion/orden-produccion/onboarding/`
- **Compatibilidad**:
  - No requiere cambios del frontend si ya consumía el onboarding de producción.
  - El backend sigue resolviendo el BOM internamente.
  - El descuento de inventario sucede automáticamente al confirmar la OP.

**Reglas del flujo**

- Se valida que cada `producto_variante` tenga un BOM activo en la empresa del usuario.
- Se calculan los insumos requeridos tomando `BomDetalle.cantidad * cantidad_op`.
- Si el BOM tiene `desperdicio`, se aplica al cálculo del consumo.
- Antes de crear definitivamente la OP, el backend valida existencias suficientes de cada insumo.
- Si hay inventario suficiente:
  - crea `OrdenProduccion`
  - crea `OrdenProduccionDetalle`
  - descuenta `Existencia`
  - registra `ConsumoProduccion` y `consumo_detalle`
  - registra `MovimientoInventario` y `MovimientoInventarioDetalle`
  - registra `AuditoriaEvento`
- Si no hay inventario suficiente o el BOM está incompleto, responde `400` y no confirma la operación.
- **Sin serie de folio de OP (#1900)**: sin serie activa de Orden de Produccion en la sucursal (en `pre-ordenes/{id}/crear-op/`, la de la pre-orden), o con su rango agotado → `400 {"serie_folio": ["<motivo>"]}` con el mensaje de la serie, p. ej. `"No se encontró una serie de folio activa para Orden de Produccion en la empresa y sucursal indicadas. Configure la serie antes de generar el documento."` o `"Rango de folios agotado"`. No crea nada (ni OP, renglones, consumos, movimientos de inventario o auditoría) y la pre-orden sigue Lista para producir, sin OP. Antes respondía `500`.

**Body (sin cambios para frontend)**

```json
{
  "empresa": 1,
  "sucursal": 1,
  "pedido": 45,
  "prioridad": 1,
  "observaciones": "OP de prueba",
  "orden_produccion_detalle": [
    {
      "producto_variante_id": 15,
      "cantidad": "3.00",
      "unidad": 1,
      "observaciones": ""
    }
  ]
}
```

- **`pedido`: opcional**, pero si se envía se valida (`400` si falla, no crea nada):
  - Debe pertenecer a la empresa del usuario.
  - Debe ser un pedido de **producción especial** (al menos una línea con `producto_nombre_externo` — mismo criterio que filtra `GET /pedidos-especiales/`, de donde el frontend debe sacar el picker en vez de listar todos los pedidos).
  - Debe tener **`clasificacion` y `fecha_confirmacion`** ya puestos por mesa de control.
  - Ejemplo de rechazo: `400 {"pedido": "El pedido no tiene ninguna línea de producción especial (muestra)."}` o `400 {"pedido": "El pedido debe estar clasificado y con fecha de confirmación antes de ligarlo a una OP."}`.
  - Omitir `pedido` por completo sigue funcionando igual que siempre (OP sin ligar a ningún pedido).
- **Aislamiento multi-empresa de los renglones** (`orden_produccion_detalle[i]`, `400` por campo, no crea nada):
  - `producto_variante_id` debe ser de la empresa del usuario (validación explícita, ya no depende del lookup de BOM).
  - `pedido_detalle` (opcional) debe ser de la empresa del usuario y, si la OP tiene `pedido`, ser un renglón de **ese** pedido: `400 {"orden_produccion_detalle": [{"pedido_detalle": ["El renglón no pertenece al pedido de la orden de producción."]}]}`. Si la OP no tiene `pedido`, solo se exige la empresa.
  - Al fijar o cambiar el `pedido` de una OP existente (`PUT`/`PATCH`), los renglones **ya guardados** con `pedido_detalle` también deben ser de ese pedido: `400 {"pedido": ["La orden de producción tiene renglones ligados a líneas de otro pedido."]}`. Quitar el pedido (`"pedido": null`) no exige nada.
  - `ruta_produccion` (encabezado, opcional) debe ser de la empresa del usuario.
  - Un id de otra empresa responde con el mismo mensaje que un id inexistente. Aplica igual al superusuario y a `PUT`/`PATCH`.

**Respuesta (resumen)**

```json
{
  "msg": "Orden de producción creada exitosamente",
  "op_id": 10,
  "folio_op": "OP-000010",
  "consumo_produccion_id": 3,
  "movimiento_inventario_id": 25,
  "movimiento_id": 901
}
```

### 6.0.1) Consumos de producción

- **Endpoints**: `GET /api/v1/produccion/consumo/`, `GET /api/v1/produccion/consumo/{id}/`, `POST /api/v1/produccion/consumo/` (body `{"op": 10}`), `POST /api/v1/produccion/consumo/{id}/confirmar/` y `/anular/` (stubs, solo responden `{"msg": ...}`). No hay `PUT`/`PATCH`/`DELETE` (`405`).
- **Respuesta**: `consumo_produccion_id`, `op`, `detalles[]` (`id`, `producto`, `producto_nombre`, `cantidad`). El `POST` solo crea el encabezado: no mueve inventario ni toca la OP (el consumo real lo registra el alta de la OP).
- **Aislamiento multi-empresa**: siempre la empresa del usuario (superusuario incluido). Listado solo con consumos de OPs propias; detalle y acciones de un consumo ajeno → `404`. `op` de otra empresa en el `POST` → `400 {"op": [...]}` con el mismo mensaje que un id inexistente. Usuario sin empresa: lista vacía y `400` al crear.

### 6.0.2) Entradas de producto terminado

- **Endpoints**: `GET /api/v1/produccion/producto-terminado-entradas/`, `GET .../{id}/`, `POST /api/v1/produccion/producto-terminado-entradas/` (body `{"op": 10, "almacen": 3, "ubicacion": 7}`, los tres requeridos), `POST .../{id}/confirmar/` y `/anular/` (stubs, solo responden `{"msg": ...}`). No hay `PUT`/`PATCH`/`DELETE` (`405`).
- **Respuesta**: `pt_entrada_id`, `op`, `almacen`, `ubicacion`. El `POST` solo crea el registro: no genera existencia ni movimiento de inventario, ni toca la OP.
- **Aislamiento multi-empresa**: siempre la empresa del usuario (superusuario incluido); la empresa de la entrada es la de su OP. Listado solo con entradas de OPs propias; detalle y acciones de una entrada ajena → `404`. En el `POST`, `op`, `almacen` y `ubicacion` deben ser de la empresa del usuario (la de `ubicacion` es la de su almacén): un id de otra empresa → `400` en ese campo con el mismo mensaje que un id inexistente. Un almacén sin empresa o una ubicación sin almacén también se rechazan. Además `ubicacion` debe pertenecer al `almacen` enviado: `400 {"ubicacion": ["La ubicación no pertenece al almacén indicado."]}`. Usuario sin empresa: lista vacía y `400` al crear.

### 6.1) Ruta Crítica de Orden de Producción

Seguimiento de los subprocesos de la OP (telas & avíos, trazo, corte, producción). Compras queda pendiente hasta nuevo aviso.

**Desarrollo de producto ya no es etapa (EC-1130).** `fecha_liberacion_paquete_tecnico` y `estatus_paquete_tecnico` se siguen exponiendo y aceptando aquí (las columnas no se borran), pero no son requisito para pasar a En produccion (§6.1.1), no cuentan en el semáforo y no son hito de la trazabilidad del pedido. **Cambio de contrato**: el `ruta_critica` del listado de OP (`GET /orden-produccion/`) ya no trae la llave `desarrollo`; son 4 etapas, `{"telas_avios", "trazo", "corte", "produccion"}`, cada una `pendiente` | `en_proceso` | `completo`, y `?ordering=ruta_critica` ordena por cuántas están en `completo` (0 a 4). Es un renglón por OP (no por línea/variante), en tabla separada de `OrdenProduccion` para que el `GET`/`PATCH` sea barato — no toca el serializer pesado con BOM/detalles anidados.

- **Endpoint**: `GET|PATCH /api/v1/produccion/orden-produccion/{op_id}/ruta-critica/`
- **GET** (y `HEAD`): pide `R-PRODUCCION-OP`; sin él, `403 {"detail": "No tienes permiso para consultar esta información."}` antes de buscar la OP. Mismo alcance que el detalle de la OP (scope multi-tenant). Si la OP no tiene ruta crítica capturada, devuelve los valores por defecto **sin crear nada** (`updated_at: null`); el renglón se crea en el primer `PATCH`.
- **Varias OPs**: `GET /api/v1/produccion/orden-produccion/ruta-critica/?op_id=1,2,3` → arreglo, una fila por OP (con `op_id`). Máx. 200 ids; ids de otra empresa o inexistentes se omiten; `op_id` faltante o no numérico → `400`.
- **PATCH**: solo usuarios del departamento **Producción** (o superuser/admin_empresa). `400 {"permiso": "Acción disponible solo para producción."}` para el resto. No pide `R-PRODUCCION-OP` (#1873): antes respondía `403` sin él aunque el usuario fuera de Producción. OP Completada (5) o Cancelada (7) → `409 {"msg": "..."}`.
- Acepta `PATCH` parcial — solo manda los campos que cambian.
- **Pasa la OP de Pendiente a Preparacion (EC-1130)** cuando al menos un campo de las etapas 2 a 5 (todos los editables de la tabla salvo los dos de desarrollo de producto) termina con valor y distinto del que tenía. Con valor: un bool en `true`, una fecha, una cantidad (`0` cuenta) o un texto con algo más que espacios. No la mueven: el cuerpo vacío, reenviar los mismos valores, un `PATCH` que solo limpia (`null`/`false`/texto en blanco), cambiar solo desarrollo de producto, ni `recalcular-consumos/` (aunque guarde `cantidad_real_corte`). Solo sale de Pendiente (Preparacion, En produccion, Revision y Detenido no se tocan) y limpiar una captura nunca la regresa a Pendiente. El cambio queda en auditoría igual que el de `estatus/` (§6.1.1), con `"origen": "ruta_critica"` y `campos_capturados`. La respuesta sigue siendo la ruta crítica (sin `estatus_op`): el cliente vuelve a pedir la OP o su `estatus/` para verlo.
- El `PATCH` bloquea la OP (y luego su ruta) antes de leer su estatus: el `409` y el paso a Preparacion usan el estatus leído con el candado. Cuesta 10 consultas; 16 cuando pasa a Preparacion.
- Los campos `fecha_existencia_*` y `fecha_kit_completo` son de solo lectura: el backend los sella con la fecha/hora actual al **marcar** su checkbox y los limpia (`null`) al **desmarcarlo**. Reenviar el mismo valor no los toca. La regla vive en el modelo, así que aplica también a escrituras fuera de la API; un renglón anterior con `kit_completo=true` y `fecha_kit_completo=null` se queda así hasta que se desmarque y vuelva a marcar. El PATCH bloquea la fila, y en OP completada/cancelada responde `409 {"msg": "La OP tiene estatus «Completado»: su ruta crítica ya no se puede editar."}`.
- Toda respuesta incluye `op_id`.

**Campos**

| Campo | Tipo | Subproceso |
|---|---|---|
| `fecha_liberacion_paquete_tecnico` | date | Desarrollo de producto (fuera del flujo, EC-1130) |
| `estatus_paquete_tecnico` | choice: `actualizada`\|`nueva`\|`espera_muestra` | Desarrollo de producto (fuera del flujo, EC-1130) |
| `existencia_tela` / `sin_existencia_tela` | bool (independientes) | Telas & avíos |
| `existencia_avios` / `sin_existencia_avios` | bool (independientes) | Telas & avíos |
| `fecha_existencia_tela` / `fecha_sin_existencia_tela` / `fecha_existencia_avios` / `fecha_sin_existencia_avios` | datetime, **read-only** | Telas & avíos |
| `fecha_real_surtido_telas` / `fecha_real_surtido_avios` | date | Telas & avíos |
| `corte_externo` | bool | Telas & avíos |
| `comentarios_telas_avios` | text | Telas & avíos |
| `kit_completo` | bool | Telas & avíos |
| `fecha_kit_completo` | datetime, **read-only** (mismo criterio que `fecha_existencia_*`) | Telas & avíos |
| `fecha_embarque_materia_prima` | date | Telas & avíos |
| `fecha_llegada_centro_confeccion` | date | Telas & avíos |
| `fecha_trazo` | date | Trazo |
| `fecha_real_corte` | date | Corte |
| `cantidad_real_corte` | decimal (string), **entero ≥ 0** o `null`; negativos/decimales → `400` | Corte |
| `corte_recibido` | bool | Producción |

**Ejemplo PATCH**

```json
{
  "existencia_tela": true,
  "fecha_real_surtido_telas": "2026-09-29",
  "kit_completo": false
}
```

**Respuesta** (mismo shape en `GET` y `PATCH`)

```json
{
  "fecha_liberacion_paquete_tecnico": null,
  "estatus_paquete_tecnico": null,
  "estatus_paquete_tecnico_display": null,
  "existencia_tela": true,
  "fecha_existencia_tela": "2026-09-29T22:41:00Z",
  "sin_existencia_tela": false,
  "fecha_sin_existencia_tela": null,
  "existencia_avios": false,
  "fecha_existencia_avios": null,
  "sin_existencia_avios": false,
  "fecha_sin_existencia_avios": null,
  "fecha_real_surtido_telas": "2026-09-29",
  "fecha_real_surtido_avios": null,
  "corte_externo": false,
  "comentarios_telas_avios": null,
  "kit_completo": false,
  "fecha_embarque_materia_prima": null,
  "fecha_trazo": null,
  "fecha_real_corte": null,
  "cantidad_real_corte": null,
  "corte_recibido": false,
  "updated_at": "2026-09-29T22:41:00Z"
}
```

### 6.1.1) Estatus de la Orden de Producción (cambio en un clic)

`OrdenProduccion.estatus_op`: `1` Pendiente · `2` Preparacion · `3` En produccion · `4` Revision · `5` Completado · `6` Detenido · `7` Cancelado. Ya **no** se cambia con el `PATCH` genérico de la OP (`estatus_op` es de solo lectura ahí): se cambia únicamente con este endpoint, que valida la transición y deja el evento en auditoría.

- **Endpoint**: `GET|POST /api/v1/produccion/orden-produccion/{op_id}/estatus/`
- **Alcance**: mismo que list/detail de OP (empresa y sucursales del usuario). OP ajena o inexistente → `404`.
- **Rendimiento**: fuera del prefetch de BOM; `GET` ≤ 3 queries, `POST` ≤ 9 (fijado en tests, no crece con el tamaño de la OP). Pensado para pedirse al hacer clic en el estatus, no en el listado (el listado ya trae `estatus_op` y `estatus_op_display`).

**GET** (y `HEAD`; pide `R-PRODUCCION-OP`: sin él, `403 {"detail": "No tienes permiso para consultar esta información."}` antes de buscar la OP): estatus actual y a dónde se puede pasar.

```json
{
  "op_id": 12, "folio_op": "OP-0012",
  "estatus_op": 2, "estatus_op_display": "Preparacion",
  "opciones": [
    {"estatus_op": 3, "etiqueta": "En produccion", "requiere_motivo": false,
     "permitido": false, "se_puede_forzar": true,
     "bloqueos": ["Telas y avíos: falta marcar el kit completo."]},
    {"estatus_op": 6, "etiqueta": "Detenido", "requiere_motivo": true,
     "permitido": true, "se_puede_forzar": false, "bloqueos": []},
    {"estatus_op": 7, "etiqueta": "Cancelado", "requiere_motivo": true,
     "permitido": true, "se_puede_forzar": false, "bloqueos": []}
  ]
}
```

Sugerencia de UI: pintar cada opción; si `permitido` es `false`, deshabilitarla y mostrar `bloqueos` (si `se_puede_forzar`, ofrecer "Forzar" con confirmación); si `requiere_motivo`, pedir un texto antes de enviar. Completado y Cancelado devuelven `opciones: []` (terminales).

**POST** — solo Producción (o superuser/admin_empresa); el resto: `400 {"permiso": "Acción disponible solo para producción."}`. Cancelar (`7`) pide además `D-PRODUCCION-OP` (`403 {"detail": "No tienes permiso para cancelar órdenes de producción (D-PRODUCCION-OP)."}`). No pide `R-PRODUCCION-OP` (#1873): antes respondía `403` sin él aunque el usuario fuera de Producción.

```json
{"estatus_op": 3, "motivo": "texto (obligatorio para 6 y 7)", "forzar": false}
```

Respuesta `200`: `{"msg": "Estatus actualizado", "op_id", "estatus_op", "estatus_op_display", "fecha_fin"}`.

| Código | Cuándo |
|---|---|
| `400` | `estatus_op` ausente/no entero/inexistente; falta `motivo` para Detenido/Cancelado; sin permiso de Producción |
| `403` | `GET` sin `R-PRODUCCION-OP`; cancelar (`7`) sin `D-PRODUCCION-OP` |
| `404` | OP de otra empresa/sucursal o inexistente |
| `409` | Transición no permitida (`{"msg", "estatus_op": <actual>}`), o faltan requisitos de ruta crítica (`{"msg", "bloqueos": [...], "se_puede_forzar"}`) |

**Transiciones**

| Desde | Puede pasar a |
|---|---|
| Pendiente | Preparacion (también sola al capturar la ruta crítica, §6.1), Detenido, Cancelado |
| Preparacion | En produccion*, Detenido, Cancelado |
| En produccion | Revision, Preparacion, Detenido, Cancelado |
| Revision | Completado, En produccion, Detenido, Cancelado |
| Detenido | Preparacion, En produccion*, Revision, Cancelado |
| Completado / Cancelado | — |

\* **Entrar a En produccion** exige de la ruta crítica (§6.1) solo `kit_completo = true` (un bloqueo). Desde EC-1130 el paquete técnico (`fecha_liberacion_paquete_tecnico`, `estatus_paquete_tecnico`, incluida la espera de muestra) ya no es requisito. Superuser/admin_empresa pueden mandar `"forzar": true` para saltarse el requisito; queda marcado en auditoría.

**Efectos**: al pasar a Completado se sella `fecha_fin` (si estaba vacía), que es lo que usa el KPI de cumplimiento a tiempo (§6.2). Ruta crítica ya no es editable en Completado/Cancelado (sin cambios).

**Auditoría**: cada cambio crea un `AuditoriaEvento` (`modulo="produccion"`, `accion="CAMBIO_ESTATUS"`, `tabla="ordenes_produccion"`, `id_registro=op_id`) con `usuario`, `ip`, `antes_json` (`estatus_op`, `estatus`), `despues_json` (`estatus_op`, `estatus`, `motivo`, `forzado`, `bloqueos_omitidos`). El paso automático de Pendiente a Preparacion al capturar la ruta crítica (§6.1, EC-1130) deja el mismo evento con `"origen": "ruta_critica"` y `campos_capturados` (los campos que lo dispararon).

### 6.2) KPIs de Órdenes de Producción (EC-412)

- **Endpoint**: `GET /api/v1/produccion/orden-produccion/kpis/`
- Un solo GET agregado en DB (sin iterar OPs en Python) — pensado para tarjetas de dashboard, no para una tabla.
- **Query params**: `meta_otd` (float, default `95`, rango `0`–`100`; el objetivo del semáforo: `verde` si `pct >= meta`, `amarillo` a ≤10 puntos, `rojo` si no), `sucursal` (id) y `fecha_desde`/`fecha_hasta` (`YYYY-MM-DD`, sobre `fecha_entrega_estimada`, la fecha compromiso de ambos KPIs). Valor inválido (`nan`/`inf`, no numérico, fuera de rango, fecha mal formada) → `400` con el mensaje en lista (`{"meta_otd": ["Debe ser un número."]}` o `{"meta_otd": ["Debe ser un número entre 0 y 100."]}`; antes de #1781 el de `meta_otd` llegaba como texto); **cualquier otro parámetro → `400`** (`{"parametros": ...}`), ya no se ignora. Los filtros aplicados se devuelven en `filtros`.
- **Alcance (#361)**: SIEMPRE la empresa activa del usuario (`Usuario.empresa`), **incluido el superusuario**; bordado/reflejante/corte de manga usan el mismo criterio desde EC-880. Es el alcance del listado, el detalle y `resumen/` de OP (`GET /orden-produccion/`, `ordenes_produccion_visibles`), para que las dos fuentes de la misma pantalla cuadren. Sin empresa asignada (cualquier usuario, incluido superusuario) → los 4 bloques responden `"disponible": false` con `"motivo": "Usuario sin empresa asignada."` (200, no 403). Dentro de la empresa: superusuario e `is_admin_empresa` ven todas las sucursales, el resto solo `sucursales_permitidas()`, también en el listado, el detalle y `resumen/` de OP, con o sin `?kpi=` (#1786).
- **`cumplimiento_a_tiempo`** (OTD): "terminada" = `estatus_op = Completado` (no por `fecha_fin`: ese campo casi nunca se llena, y decidir por su presencia contaba Canceladas y perdía Completadas sin fecha). `ops_a_tiempo / ops_terminadas`; a tiempo = tiene `fecha_fin` **y** `fecha_entrega_estimada`, y `fecha_fin <= fecha_entrega_estimada`. Una OP Completada sin alguna de esas dos fechas cuenta en `ops_terminadas` pero no en `ops_a_tiempo` ni en `ops_tardias` (no se puede afirmar que llegó tarde sin ambos datos). **Invariante**: `ops_a_tiempo + ops_tardias + ops_sin_clasificar == ops_terminadas` (#362) — usa estos 3 totales, no restes `ops_terminadas - ops_a_tiempo`, porque esa resta también incluye las sin clasificar. `drill_down_tardias[]` (máx. 20, puede ser menor que `ops_tardias`) trae `op_id`, `folio_op`, `fecha_fin` (hora local, no UTC), `fecha_entrega_estimada`.
- **`ops_atrasadas`**: cuenta OPs no `Completado`/`Cancelado` con `fecha_entrega_estimada` ya vencida. `drill_down[]` (máx. 20) trae `op_id`, `folio_op`, `fecha_entrega_estimada`, `dias_vencida`. Por construcción, ninguna OP puede aparecer aquí **y** en `cumplimiento_a_tiempo` a la vez (uno exige `Completado`, el otro lo excluye).
- **`avance_produccion` y `eficiencia_linea` vienen `"disponible": false`** con un `"motivo"` explicando por qué — el esquema actual no registra piezas terminadas por OP (solo piezas programadas en `OrdenProduccionDetalle`), ni SAM, operarios asignados o minutos trabajados. No se inventan estos dos KPIs con datos que no existen; se habilitan cuando se defina cómo capturar esa información.
- **Drill-down completo**: `drill_down_tardias` y `ops_atrasadas.drill_down` traen máx. 20 (ordenadas de forma estable) con `*_total` y `*_truncado`. Para todas las OP de un conjunto: `GET /api/v1/produccion/orden-produccion/?kpi=terminadas|a_tiempo|tardias|sin_clasificar|atrasadas` (misma definición que el KPI). El listado además acepta `estatus_op` (uno o varios, EC-1063), `sucursal`, `fecha_desde`, `fecha_hasta` (`fecha_entrega_estimada`), `fecha_inicio_desde`/`_hasta` y `fecha_fin_desde`/`_hasta` (EC-1068), `search` y `ordering` (EC-1063), **excluye las dadas de baja** (`activo=false`, como los KPIs), expone `fecha_entrega_estimada` y se pagina **solo si** se manda `page` o `page_size` (sin ellos devuelve la lista completa, como antes). El listado usa siempre el mismo alcance que los KPIs, con o sin `kpi`: empresa activa y, para quien no es superusuario ni admin, sus sucursales (#1786). Un `kpi` que no es de la lista → `400 {"kpi": ["Debe ser uno de: terminadas, a_tiempo, tardias, sin_clasificar, atrasadas."]}`, también en `resumen/` (#1781; antes el mensaje llegaba como texto).

**Respuesta**

```json
{
  "generado_en": "2026-10-07T18:00:00Z",
  "filtros": { "meta_otd": 95.0, "sucursal": null, "fecha_desde": null, "fecha_hasta": null },
  "cumplimiento_a_tiempo": {
    "disponible": true,
    "pct": 87.5,
    "meta": 95.0,
    "semaforo": "amarillo",
    "ops_terminadas": 40,
    "ops_a_tiempo": 35,
    "ops_tardias": 4,
    "ops_sin_clasificar": 1,
    "drill_down_tardias": [
      { "op_id": 112, "folio_op": "OP-000112", "fecha_fin": "2026-10-01T12:00:00-06:00", "fecha_entrega_estimada": "2026-09-28" }
    ],
    "drill_down_tardias_total": 4,
    "drill_down_tardias_truncado": false,
    "listado": "?kpi=tardias"
  },
  "avance_produccion": {
    "disponible": false,
    "motivo": "No se registra piezas terminadas por OP en el esquema actual (solo piezas programadas)."
  },
  "eficiencia_linea": {
    "disponible": false,
    "motivo": "No existen campos de SAM, operarios asignados ni minutos trabajados en el esquema actual."
  },
  "ops_atrasadas": {
    "disponible": true,
    "total": 5,
    "nota": "Solo cuenta OPs vencidas (fecha_entrega_estimada pasada); no incluye 'en riesgo por avance'.",
    "drill_down": [
      { "op_id": 120, "folio_op": "OP-000120", "fecha_entrega_estimada": "2026-10-02", "dias_vencida": 5 }
    ],
    "drill_down_total": 5,
    "drill_down_truncado": false,
    "listado": "?kpi=atrasadas"
  }
}
```

### 7) Orden de Bordado Onboarding (patrón sencillo / manual)

- **Endpoints CRUD**:
  - `GET /api/v1/produccion/orden-bordado/` — listado (ligero, con cobertura)
  - `POST /api/v1/produccion/orden-bordado/` — alta: `201` como `onboarding/` (#1875; antes `200`)
  - `GET /api/v1/produccion/orden-bordado/{id}/` — detalle
    - Entrega: encabezado OB + `detalles[]` completo (ubicaciones/configuración bordado), `cantidad_cubierta/contratada`, parcialidad por línea (`cantidad_pedido/asignada/pendiente`), `otras_ordenes_del_pedido[]`, `reparto_por_talla_aproximado`.
    - **Nuevo (último cambio)**: `pedido_vinculado: {id, folio}`, `avances[]` (historial de producción por operador), `resumen_avance` (totales + % avance), `maquina_asignada`.
    - **No incluye** lista de documentos ligados al pedido (cotización/OC/factura/...): la OB es documento de taller. Si los necesitas, usa `GET /api/v1/ventas/pedidos/{id}/`.
  - `PATCH /api/v1/produccion/orden-bordado/{id}/` — editar encabezado (estatus, máquina, prioridad, observaciones, reasignar operador).
  - `DELETE /api/v1/produccion/orden-bordado/{id}/` — soft delete (`activo=False`). Libera cupo del pedido para nuevas OBs.
- **Avances de producción (registrar bordado del día)**:
  - `GET /api/v1/produccion/bordado-avances/?ob=42` — listado filtrado por OB.
  - `POST /api/v1/produccion/bordado-avances/` — registrar producción. **En el body NO mandar `usuario`**: el backend usa SIEMPRE `request.user` (operador conectado). Body: `{ "ob": 42, "cantidad_bordada": 20, "puntadas_por_pieza": 5000, "comentario": "Turno matutino" }`. **Captura simple por OB (sin talla/SKU):** solo piezas totales + puntadas por pieza (obligatorias). `puntadas_total = puntadas_por_pieza × cantidad_bordada` lo calcula el backend (también al editar). `orden_bordado_detalle`, `pedido_detalle_talla` y `puntadas_total` son solo lectura; los avances por talla ya capturados se conservan y siguen sumando al total.
  - `DELETE /api/v1/produccion/bordado-avances/{id}/` — soft delete.
- **Onboarding**:
  - `GET /api/v1/produccion/orden-bordado/onboarding/`
  - `POST /api/v1/produccion/orden-bordado/onboarding/`
  - `GET /api/v1/produccion/orden-bordado/onboarding/pedidos/` (EC-1096; igual en `orden-reflejante/` y `orden-corte-manga/`): los pedidos de `pedidos` del GET de onboarding como selector con búsqueda en servidor. Mismo alcance, elegibilidad (calculada en SQL), permisos (los códigos de lectura del onboarding) y orden (`-created_at, -id`). Contrato de los `selector/`: `q` (folio; cliente por nombre del catálogo y por nombre, razón social y RFC guardados en el pedido; con dígitos, con o sin `#`, también el `id` del pedido, #1864), `limit` (50 por omisión, máx. 500), `offset` e `ids`, siempre `{count, next, previous, results}`. Fila ligera, sin `detalles`: `{id, folio, cliente, cliente_nombre, sucursal, sucursal_nombre, programado, disponible_programado, elegible}` (`programado` con la forma del onboarding). `ids=1,2` resuelve lo ya elegido sin `q` ni la elegibilidad, pero sí el alcance: un pedido que ya no se puede elegir sale con `elegible: false` y su saldo actual (p. ej. `disponible_programado: 0`), después de los elegibles; uno fuera de alcance o dado de baja no sale (uno cancelado sí, como en el detalle de Ventas, #1118). Sin `ids`, todos son `elegible: true`. `onboarding/pedidos/` no cambia el GET de onboarding.
  - **`cliente_nombre` (#1870; igual en `orden-reflejante/` y `orden-corte-manga/`)**: en `pedidos` (también con `?pedido=`) y en `onboarding/pedidos/` es el nombre congelado en el pedido (`cliente_nombre`, el que muestran y buscan Ventas y Surtido) y, sólo si está vacío o en blanco, el del catálogo; sin espacios a los lados. Antes era siempre el del catálogo, que puede haber cambiado después del pedido. Mismas consultas.
  - **Un pedido y modo catálogos (EC-1097; igual en `orden-reflejante/` y `orden-corte-manga/`)**. Sin parámetros, la respuesta de siempre `{pedidos, operadores, preview}`.
    - `GET onboarding/?pedido=<id>`: la misma forma, con `pedidos` acotada a ese pedido: `[fila]` (la misma fila de la lista, con `detalles`) si es elegible y lo ves, `[]` si no existe, está fuera de tu empresa o sucursales o ya no es elegible (cubierto, retenido, sin programar al destino, dado de baja). La elegibilidad no cambia. Id no numérico o `<= 0` → `400 {"pedido": ["Debe ser un id numérico mayor a 0."]}`. Mismo criterio que `compras/recepciones/onboarding/?orden_compra_id=` (#1578).
    - `?pedido=<id>&vista=detalle`: solo `{"pedidos": [...]}` (sin `operadores` ni `preview`): el paso 2. `vista=detalle` sin `pedido` no cambia nada.
    - `?vista=catalogos`: solo `{"preview": {"folio_ob_sugerido": ...}}` (`folio_or_sugerido` / `folio_ocm_sugerido`): el paso 1, que elige el pedido en `onboarding/pedidos/`. Sin `operadores`: el alta asigna siempre a quien la crea. Con `pedido` → `400 {"vista": [...]}`.
    - Otro valor de `vista` no cambia nada. Ninguno de los dos crece en consultas con el número de pedidos.
  - **Permisos del onboarding (EC-1097)**: el `GET` (y `HEAD`) pide `R-PRODUCCION-OB` / `R-PRODUCCION-OR` / `R-PRODUCCION-CM` (sin él, `403` antes de leer los parámetros); el `POST` pide solo `C-PRODUCCION-OB` / `C-PRODUCCION-OR` / `C-PRODUCCION-CM`, como `POST orden-*/`. Antes el `POST` exigía también el `R-`.

**GET onboarding — shape**

```json
{
  "pedidos": [
    {
      "id": 125,
      "folio": "PD-000125",
      "cliente": 15,
      "cliente_nombre": "Cliente Demo",
      "sucursal": 1,
      "sucursal_nombre": "Matriz",
      "programado": {
        "cantidad": 25.0,
        "fecha": "2026-01-10T16:32:00.000000+00:00",
        "usuario_nombre": "Ana Torres"
      },
      "detalles": [
        {
          "pedido_detalle_talla_id": 8821,
          "pedido_detalle_id": 3301,
          "producto_id": 77,
          "producto_nombre": "Gorra Legionario",
          "talla_id": 4,
          "talla_nombre": "CH",
          "color_id": 9,
          "color_nombre": "Azul Marino",
          "cantidad_pedido": 25.0,
          "cantidad_asignada": 10.0,
          "cantidad_pendiente": 15.0,
          "posicion_sugerida": "F",
          "ubicaciones": [
            {
              "codigo": "F",
              "ancho_cm": 10,
              "alto_cm": 5,
              "color_hilo": "ROJO"
            }
          ],
          "foto": { "url": "https://cdn.empresa.com/ref/bordado_gorra.jpg" },
          "notas": "Centrado en pecho"
        }
      ]
    }
  ],
  "operadores": [{ "id": 8, "nombre": "Juan Pérez" }],
  "preview": {
    "folio_ob_sugerido": "OB-20260730-001"
  }
}
```

**Reglas del GET onboarding**

**POST** (OB/OR/OCM): el pedido debe estar programado por Mesa de Control hacia el destino del endpoint (`BORDADO`/`REFLEJANTE`/`CORTE_MANGA`); si no → `400 {"pedido": [...]}`. Mismo criterio que este GET.

| Campo                                      | Regla                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| ------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `pedidos`                                  | Solo pedidos con al menos una `PedidoDetalleTalla` con `lleva_bordado=True` **y con saldo pendiente** (si todas sus líneas están cubiertas al 100% por OBs activas, el pedido no aparece) **y que mesa de control ya programó explícitamente hacia `BORDADO`** (`PATCH /api/v1/ventas/pedidos/{id}/programar/`). **Filtro fijo, sin excepción**: un pedido con bordado pendiente pero sin esa programación **no aparece aquí**, aunque tenga todo lo demás en orden — es la forma en que Mesa de Control decide qué se manda a producción. Scope por la `empresa` activa: superusuario e `is_admin_empresa` ven todas sus sucursales y el resto solo `sucursales_permitidas()`, igual que el POST (#1446).                                                                                                                                                                                                                                                                                                                           |
| `pedidos[].programado`                     | `{cantidad, fecha, usuario_nombre}` leído tal cual de `Pedido.programacion_conf` para el destino `BORDADO` (sumando si hubiera más de una fila programada a ese destino) — **nunca viene `null` en este listado**, porque `null` significa "no programado", y esos pedidos ya no aparecen (ver fila de arriba). Es informativo: la OB se sigue armando igual que siempre, a partir de `detalles[]` (que sale de `PedidoDetalleTalla.lleva_bordado=True`), no de este campo.                                                                                                                                                                                                                                                                                                    |
| `pedidos[].detalles[]`                     | Líneas del pedido que llevan servicio de bordado (una por cada combinación `producto + talla + color`) y con `cantidad > 0` —mismo criterio que aplica el POST, para no ofrecer renglones que luego rechaza—. Incluye `cantidad_pedido` y el preview de ubicaciones/foto/notas extraído desde `bordado_config`. Un pedido que sí aparece viaja con **todas** sus líneas, incluidas las ya agotadas (`cantidad_pendiente = 0`), para que el frontend pueda marcarlas.                                                                                                                                                                                                                                          |
| `cantidad_asignada` / `cantidad_pendiente` | Por línea. `cantidad_asignada` es la suma de `OrdenBordadoDetalle.cantidad` de **todas las OBs activas** de ese pedido para esa línea; `cantidad_pendiente = max(0, cantidad_pedido - cantidad_asignada)`. Es el valor con el que el frontend debe pre-llenar el selector de cantidades: usar `cantidad_pedido` ofrece piezas ya programadas y el POST las rechaza con 400. Los renglones de OB cuya `talla` quedó en `NULL` (los genera el pipeline de picking cuando la talla no trae `variante`) no se pueden atribuir a una talla concreta y se descuentan del pendiente de las líneas del mismo `pedido_detalle`, así que el **total por renglón** es exacto aunque el reparto por talla sea aproximado. |
| `sku` / `sku_proscai`                      | Por línea. `sku`: el de la variante de catálogo o, en muestras, `sku_muestra` (una muestra sin SKU no se ofrece). `sku_proscai`: código Proscai del **producto**, con el de la variante sólo si el del producto está vacío; `null` en muestras. Se conserva así (contrato del front, EC-1054). Además, por separado (#1684): `producto_cod_proscai`, el del producto de la línea (`null` en muestras o sin código), y `variante_cod_proscai`, el de la variante (en el catálogo oficial, igual al SKU; `null` sin variante o sin código). Sin consultas extra. |
| `operadores`                               | `Usuarios` activos de la empresa ordenados por nombre/email.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `preview.folio_ob_sugerido`                | Usa SSoT `SerieFolio.preview_siguiente_folio()` (mismo modelo `nucleo.models.SerieFolio`). **Preview SIN consumo** (no gasta folio, no incrementa `folio_actual`). `null` sin serie activa, con el rango agotado o si el cálculo falla; una falla inesperada queda en el log del servidor con la empresa y la sucursal (#1874) en lugar de perderse.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| Sin empresa / sin sucursales asignadas     | Devuelve listas vacías `[]` sin error.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |

**POST onboarding**

- **Mismo save que `create` tradicional** — usa el `OrdenBordadoSerializer` estándar.
- Body requerido mínimo: `{ "pedido": 125 }`.
- Opcionales: `prioridad`, `observaciones`.
- **Body opcional para selección de cantidades** (el ajuste nuevo): `detalles_override[]`. Si se envía, cada objeto del arreglo selecciona qué líneas y qué cantidades incluir en la OB.
- **Sin `detalles_override[]` (backwards compatible)**: comportamiento actual, se crean todas las líneas con 100% de su cantidad.
- **Con `detalles_override[]`**: solo se incluyen las líneas enviadas, con la cantidad solicitada. Nunca puede exceder `cantidad_pedido` (SSoT de `PedidoDetalleTalla.cantidad`).
- **Sin serie de folio (#1900; igual en OR y OCM)**: sin serie activa del tipo (Orden de Bordado, de Reflejante o de Corte de Manga) en la sucursal del pedido, o con su rango agotado, `POST orden-*/` y `POST orden-*/onboarding/` responden `400 {"serie_folio": ["<motivo>"]}` con el mensaje de la serie (p. ej. `"No se encontró una serie de folio activa para Orden de Bordado en la empresa y sucursal indicadas. Configure la serie antes de generar el documento."` o `"Rango de folios agotado"`), sin crear la orden ni consumir folio. Antes respondían `500`.

Ejemplo body con selección parcial:

```json
{
  "pedido": 125,
  "prioridad": 2,
  "observaciones": "Primera mitad para taller A",
  "detalles_override": [
    { "pedido_detalle_talla_id": 8821, "cantidad": 15 },
    { "pedido_detalle_talla_id": 8822, "cantidad": 10 }
  ]
}
```

**Validaciones del serializer + service sobre `detalles_override[]` (y sin override)**

| Error                                                                                                                                        | HTTP Status                                                                                                                                                                         |
| -------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| IDs `pedido_detalle_talla_id` repetidos, inválidos, o que no pertenecen al mismo `pedido` que el body                                        | 400                                                                                                                                                                                 |
| `cantidad` no numérica, `<= 0`, fraccionaria (debe ser entero de piezas), o mayor a `PedidoDetalleTalla.cantidad` del renglón del pedido     | 400                                                                                                                                                                                 |
| Alguna línea enviada tiene `lleva_bordado=False`                                                                                             | 400                                                                                                                                                                                 |
| `detalles_override[]` vacío (no se seleccionó nada)                                                                                          | 400                                                                                                                                                                                 |
| Se intenta **crear sin override** una OB para un pedido que ya tiene una activa con el 100% de sus líneas                                    | 409 Conflict (mantiene la regla legacy SSoT, ver abajo)                                                                                                                             |
| **`ya_asignado + nuevo > disponible`** por alguna línea combinando todas las OBs activas (regla nueva de fraccionamiento seguro)             | 400                                                                                                                                                                                 |
| Se envía `detalles_override[]` seleccionando **solamente una parte** de las líneas y/o cantidades parciales **sin exceder el cupo restante** | Se permite (`201`). **No dispara 409**; se pueden crear múltiples OBs parciales activas hasta completar el pedido —la constraint que lo impedía se removió en la migración `0026`—. |

> **Regla de fraccionamiento SSoT** (`OrdenBordadoService._cantidades_asignadas_por_linea`): la suma de todos los `OrdenBordadoDetalle` activos para el mismo `(pedido_detalle_id, talla_id)` **no puede superar** `PedidoDetalleTalla.cantidad`. El error 400 del caso de exceso retorna además `detalles_exceso[]` con la línea exacta, lo pedido, lo ya asignado, lo nuevo solicitado y el cupo restante:```json
> {
> "err": "No se puede generar la orden de bordado...",
> "detalles_exceso": [

    "  - talla_id=4 pedido_detalle_id=3301: pedido=25.0, ya_asignado=15.0, solicitado=15.0, disponible_restante=10.0"

]
}

````

**SSoT de la configuración del bordado — SIN duplicación**

> Toda la configuración de bordado/ubicaciones/foto vive únicamente en `PedidoDetalleTalla.bordado_config` (modelo `ventas.PedidoDetalleTalla`, campos `lleva_bordado` + `bordado_config`). `OrdenBordadoDetalle` **no duplica** ese JSON; lo consulta en tiempo real por FK cruzada (`pedido_detalle_id` + `talla_id`), con caché por serializer para evitar N+1 en respuestas de `list`/`retrieve`.
>
> Lo que SÍ se guarda en `OrdenBordadoDetalle` (campos escalares de snapshot, legacy / compatibilidad):
> - `posicion_bordado` → derivado con fallback: `bordado_config.posicion` → `bordado_config.ubicaciones[0].codigo` → `bordado_config.ubicaciones[0].nombre`
> - `colores_hilo`, `puntadas` → si vienen en `bordado_config` o en la primera ubicación
> - `color` → tomado directamente de `PedidoDetalle.color` (FK del renglón de pedido)

**Respuesta 201 OK**

```json
{
  "id": 38,
  "pedido_folio": "PED-000001",
  "folio_bordado": "2026-OB-00001",
  "detalles": [
    {
      "id": 39,
      "producto_nombre": "Gorra Legionario",
      "talla_nombre": "CH",
      "color_nombre": "Azul Marino",
      "cantidad": 10.0,
      "posicion_bordado": "F",
      "colores_hilo": 2,
      "puntadas": 1500,
      "bordado_config": {
        "ubicaciones": [
          { "codigo": "F", "ancho_cm": 10, "alto_cm": 5, "color_hilo": "ROJO" }
        ],
        "foto": { "url": "https://cdn.empresa.com/ref/bordado_gorra.jpg" },
        "notas": "Centrado en pecho"
      },
      "ubicaciones": [
        { "codigo": "F", "ancho_cm": 10, "alto_cm": 5, "color_hilo": "ROJO" }
      ],
      "foto": { "url": "https://cdn.empresa.com/ref/bordado_gorra.jpg" },
      "notas": "Centrado en pecho"
    }
  ]
}
````

Campos calculados en `detalles[]` (todos read-only, derivados del SSoT `PedidoDetalleTalla.bordado_config`):

| Campo            | Fuente / Regla                                                                                                                                   |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| `bordado_config` | JSON íntegro desde `PedidoDetalleTalla.bordado_config` (misma llave que usó Cotizaciones → Pedido). Retorna `null` si la talla no trae config.   |
| `ubicaciones[]`  | `bordado_config.ubicaciones` cuando es arreglo, de lo contrario `[]`.                                                                            |
| `foto`           | Busca la primera llave no vacía entre `foto / imagen / imagen_url / foto_url`. Si es string retorna `{ "url": string }`; si es dict lo deja así. |
| `notas`          | Busca la primera llave no vacía entre `notas / observaciones / comentarios`; `null` si ninguna.                                                  |

**Django Admin** — Producción

- `OrdenesBordado` (`OrdenesBordadoAdmin`): `list_display` id/folio/empresa/sucursal/pedido/estatus/usuario_asignado/prioridad, filtros y búsqueda por folio OB, folio de pedido, empresa, sucursal y operador. Incluye inline `OrdenBordadoDetalleInline` (renglones de la orden).
- `OrdenBordadoDetalle` (`OrdenBordadoDetalleAdmin`): listado standalone con filtros cruzados por `ob__empresa`, `ob__sucursal`, `estatus_bordado`, talla, color y `posicion_bordado`; búsqueda por folio OB, pedido, producto y posición.

**Ficha OB — Campos NUEVOS en `GET /api/v1/produccion/orden-bordado/{id}/`**

> Útiles para la ficha "hoja física de taller" de Next.js.
> ⚠️ **Nuevo enum estatus_bordado (NO se automatiza NINGÚN cambio — lo maneja el operador)**: 1 Sin trabajar (default), 2 Programado, 3 Ponchado, 4 Arreglo, 5 Bordando, 6 Detenido, 7 Finalizado. (Valor 8 = Cancelado legacy — no se muestra en UI).

```json
{
  "id": 42,
  "folio_bordado": "OB-20260818-0042",
  "estatus_bordado": 5,
  "estatus_bordado_display": "Bordando",
  "prioridad": 1,
  "maquina_asignada": "Barudan 1",
  "proveedor": 27,
  "proveedor_nombre": "Bordados Martínez S.A.",
  "proveedor_display": {
    "id": 27,
    "codigo": "PROV-BORD-027",
    "nombre": "Bordados Martínez S.A.",
    "razon_social": "Bordados Martínez S.A. de C.V.",
    "tipo": "Produccion",
    "rfc": "BMA890101ABC",
    "email": "produccion@bordadosmartinez.com",
    "telefono": "5512345678",
    "contacto_principal": "Ing. Pedro Martínez"
  },
  "observaciones": "Cliente pide logo nítido",
  "usuario_asignado": 5,
  "usuario_nombre": "Juan Pérez (supervisor)",
  "cantidad_cubierta": 60,
  "cantidad_contratada": 100,
  "cobertura_completa": false,

  "detalles": [
    {
      "id": 101,
      "pedido_detalle_id": 3301,
      "producto_nombre": "Playera",
      "talla_nombre": "M",
      "color_nombre": "Negro",
      "cantidad": 40,
      "puntadas": 8000,
      "posicion_bordado": "F",
      "tipo_servicio_bordado": "Combinado",
      "tipo_servicio_bordado_display": "Combinado (2+ técnicas)",
      "tipos_servicio": ["NUEVO_PONCHADO", "SUBLIMADO"],
      "tipos_servicio_display": [
        { "value": "NUEVO_PONCHADO", "label": "Nuevo ponchado" },
        { "value": "SUBLIMADO", "label": "Sublimado" }
      ],
      "descripcion_servicio": "Logo nítido + sublimado cuello"
    },
    {
      "id": 102,
      "pedido_detalle_id": 3301,
      "producto_nombre": "Playera",
      "talla_nombre": "L",
      "color_nombre": "Negro",
      "cantidad": 20,
      "puntadas": 8000,
      "posicion_bordado": "F",
      "tipo_servicio_bordado": "Plano",
      "tipo_servicio_bordado_display": "Bordado Plano",
      "tipos_servicio": ["DTF"],
      "tipos_servicio_display": [{ "value": "DTF", "label": "DTF" }],
      "descripcion_servicio": null
    }
  ],

  "avances": [
    {
      "id": 1,
      "fecha": "2026-08-18T09:15:00Z",
      "usuario": 4,
      "usuario_nombre": "María Gómez",
      "orden_bordado_detalle": 101,
      "orden_bordado_detalle_display": {
        "id": 101,
        "producto_nombre": "Playera",
        "talla_nombre": "M",
        "color_nombre": "Negro",
        "cantidad_programada": 40,
        "posicion_bordado": "F"
      },
      "pedido_detalle_talla": 8821,
      "pedido_detalle_talla_display": {
        "id": 8821,
        "pedido_detalle_id": 3301,
        "talla_nombre": "M",
        "cantidad_pedido": 100
      },
      "cantidad_bordada": 25,
      "puntadas_por_pieza": 8000,
      "puntadas_realizadas": 200000,
      "puntadas_total": 200000,
      "comentario": "Turno matutino"
    },
    {
      "id": 2,
      "fecha": "2026-08-18T14:35:00Z",
      "usuario": 7,
      "usuario_nombre": "Luis Rodríguez",
      "orden_bordado_detalle": 101,
      "orden_bordado_detalle_display": {
        "id": 101,
        "producto_nombre": "Playera",
        "talla_nombre": "M",
        "color_nombre": "Negro",
        "cantidad_programada": 40,
        "posicion_bordado": "F"
      },
      "pedido_detalle_talla": 8821,
      "pedido_detalle_talla_display": {
        "id": 8821,
        "pedido_detalle_id": 3301,
        "talla_nombre": "M",
        "cantidad_pedido": 100
      },
      "cantidad_bordada": 15,
      "puntadas_por_pieza": 8000,
      "puntadas_realizadas": 120000,
      "puntadas_total": 120000,
      "comentario": "Terminé la talla M — vengo de la Playera talla CH"
    },
    {
      "id": 3,
      "fecha": "2026-08-18T15:10:00Z",
      "usuario": 4,
      "usuario_nombre": "María Gómez",
      "orden_bordado_detalle": 102,
      "orden_bordado_detalle_display": {
        "id": 102,
        "producto_nombre": "Playera",
        "talla_nombre": "L",
        "color_nombre": "Negro",
        "cantidad_programada": 20,
        "posicion_bordado": "F"
      },
      "pedido_detalle_talla": 8822,
      "pedido_detalle_talla_display": {
        "id": 8822,
        "pedido_detalle_id": 3301,
        "talla_nombre": "L",
        "cantidad_pedido": 50
      },
      "cantidad_bordada": 8,
      "puntadas_por_pieza": 8000,
      "puntadas_realizadas": 64000,
      "puntadas_total": 64000,
      "comentario": "Empiezo talla L"
    }
  ],

  "resumen_avance": {
    "cantidad_programada": 60,
    "cantidad_bordada_total": 48,
    "puntadas_presupuesto": 16000,
    "puntadas_por_pieza_promedio": 8000,
    "puntadas_realizadas": 384000,
    "puntadas_total": 384000,
    "porcentaje_avance": 80.0,
    "puntadas_porcentaje_avance": 80.0,
    "por_detalle": [
      {
        "orden_bordado_detalle_id": 101,
        "producto_nombre": "Playera",
        "talla_nombre": "M",
        "color_nombre": "Negro",
        "posicion_bordado": "F",
        "cantidad_programada": 40,
        "puntadas_presupuesto": 8000,
        "cantidad_bordada": 40,
        "puntadas_por_pieza_promedio": 8000,
        "puntadas_realizadas": 320000,
        "puntadas_total": 320000,
        "porcentaje_avance": 100.0,
        "puntadas_porcentaje_avance": 100.0,
        "operadores": [
          {
            "usuario_id": 4,
            "usuario_nombre": "María Gómez",
            "cantidad_bordada": 25,
            "puntadas_por_pieza_promedio": 8000,
            "puntadas_realizadas": 200000,
            "puntadas_total": 200000
          },
          {
            "usuario_id": 7,
            "usuario_nombre": "Luis Rodríguez",
            "cantidad_bordada": 15,
            "puntadas_por_pieza_promedio": 8000,
            "puntadas_realizadas": 120000,
            "puntadas_total": 120000
          }
        ]
      },
      {
        "orden_bordado_detalle_id": 102,
        "producto_nombre": "Playera",
        "talla_nombre": "L",
        "color_nombre": "Negro",
        "posicion_bordado": "F",
        "cantidad_programada": 20,
        "puntadas_presupuesto": 8000,
        "cantidad_bordada": 8,
        "puntadas_por_pieza_promedio": 8000,
        "puntadas_realizadas": 64000,
        "puntadas_total": 64000,
        "porcentaje_avance": 40.0,
        "puntadas_porcentaje_avance": 40.0,
        "operadores": [
          {
            "usuario_id": 4,
            "usuario_nombre": "María Gómez",
            "cantidad_bordada": 8,
            "puntadas_por_pieza_promedio": 8000,
            "puntadas_realizadas": 64000,
            "puntadas_total": 64000
          }
        ]
      }
    ]
  },

  "otras_ordenes_del_pedido": [],
  "pedido_vinculado": { "id": 125, "folio": "PD-000125" },
  "reparto_por_talla_aproximado": false
}
```

| Campo                                                     | Tipo        | Fuente / Regla                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| --------------------------------------------------------- | ----------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `maquina_asignada`                                        | str/null    | Campo editable. **Texto libre**: el operador escribe "M1", "Máquina 2", "Barudan 1", etc. (sin catálogo hoy).                                                                                                                                                                                                                                                                                                                                                                                                     |
| `proveedor`                                               | int/null    | Campo editable. **FK al catálogo `terceros.Proveedor`** (usa el selector estándar de proveedores igual que Compras/Finanzas). NULL = bordado en planta interna, no subcontratado.                                                                                                                                                                                                                                                                                                                                 |
| `proveedor_nombre`                                        | str/null    | Read-only. Label corto del proveedor: `obj.proveedor.nombre`. NULL si `proveedor` es null.                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `proveedor_display`                                       | object/null | Read-only. Label expandido para chip UI: `{id, codigo, nombre, razon_social, tipo, rfc, email, telefono, contacto_principal}`. NULL si no hay proveedor asignado.                                                                                                                                                                                                                                                                                                                                                 |
| `detalles[].tipo_servicio_bordado`                        | str         | Campo editable **single-pick LEGACY** (8 técnicas). Valores: `Plano`, `3D`, `Chenille`, `Aplicacion`, `Reflectante`, `Metalico`, `Combinado`, `Otro`. Provisto de migración 0032. Se mantiene por data QA existente.                                                                                                                                                                                                                                                                                              |
| `detalles[].tipo_servicio_bordado_display`                | str         | Read-only. Label humano del single-pick legacy (ej: `"Bordado 3D (Puff)").                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `detalles[].tipos_servicio`                               | str[]       | 🆕 **READ-ONLY desde SSoT Ventas** (5 checkboxes servicios). Array keys = `PedidoDetalleTalla.bordado_config.tipos_servicio`: `NUEVO_PONCHADO`, `SERIGRAFIA`, `SUBLIMADO`, `DTF`, `REVELADO`. Choices centralizados en `ventas.servicios_bordado.TipoServicioBordado`. NO editable en Producción (si cambia el diseño se edita Ventas). Fallback lee JSON propio de OB por compatibilidad histórica.                                                                                                              |
| `detalles[].tipos_servicio_display`                       | obj[]       | Read-only. Labels humanos traducidos para UI: `[{"value": "NUEVO_PONCHADO", "label": "Nuevo ponchado"}]`.                                                                                                                                                                                                                                                                                                                                                                                                         |
| `detalles[].descripcion_servicio`                         | str/null    | Campo editable **texto libre legacy** (migración 0032). Nota larga sobre técnica empleada. NULL permitido.                                                                                                                                                                                                                                                                                                                                                                                                        |
| `avances[]`                                               | array       | Historial de producción por OB. Lo llena `POST /produccion/bordado-avances/`. Orden: `fecha` DESC.                                                                                                                                                                                                                                                                                                                                                                                                                |
| `avances[].usuario`                                       | int         | FK al operador. **NO editable desde frontend**: backend siempre usa el `request.user` que envió el POST.                                                                                                                                                                                                                                                                                                                                                                                                          |
| `avances[].orden_bordado_detalle`                         | int/null    | FK al renglón concreto de la OB (la talla/SKU de esta tanda de producción). **Recomendado siempre mandarlo** desde el selector del frontend.                                                                                                                                                                                                                                                                                                                                                                      |
| `avances[].orden_bordado_detalle_display`                 | object      | Label listo para pintar en chip: producto, talla, color, cantidad programada, posición. NULL si el registro es viejo (antes del ajuste por talla).                                                                                                                                                                                                                                                                                                                                                                |
| `avances[].pedido_detalle_talla`                          | int/null    | FK al `PedidoDetalleTalla`. **Backend lo autocompleta** si mandaste `orden_bordado_detalle_id` (no tienes que buscarlo tú en Ventas).                                                                                                                                                                                                                                                                                                                                                                             |
| `avances[].puntadas_por_pieza`                            | int         | **NUEVO**. Contador de puntadas POR PRENDA (1 pieza). 0 si no se capturó (registros legacy).                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `avances[].puntadas_realizadas`                           | int         | Puntadas REALES de esta tanda (puedes meter el total de la tanda directamente o dejar que `puntadas_total` lo calcule). Distinto de `detalles[].puntadas` = presupuesto estimado por línea.                                                                                                                                                                                                                                                                                                                       |
| `avances[].puntadas_total`                                | int         | **NUEVO y read-only calculado**. Resultado de `puntadas_por_pieza × cantidad_bordada`. Backend lo calcula automáticamente si `puntadas_por_pieza > 0`; si frontend envía valor, se sobreescribe con el cálculo (fuente de verdad).                                                                                                                                                                                                                                                                                |
| `resumen_avance.porcentaje_avance`                        | float       | **% por PIEZAS**: `cantidad_bordada / cantidad_programada × 100`. Métrica tradicional.                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `resumen_avance.puntadas_presupuesto`                     | int         | Suma pelada de `detalles[].puntadas`, que es el presupuesto **POR PIEZA** de cada renglón (una prenda). **NO es el presupuesto total de la OB** — para eso hay que escalarlo por `cantidad` de cada renglón, que es justo lo que hace el denominador de `puntadas_porcentaje_avance`.                                                                                                                                                                                                                             |
| `resumen_avance.puntadas_porcentaje_avance`               | float       | 🆕 **% por PUNTADAS** (fórmula 2.0.1): `puntadas_total_global / Σ(puntadas_i × cantidad_i) × 100`, redondeado a 2 decimales. El denominador se ESCALA por las piezas programadas de cada renglón porque `puntadas_total` acumula las puntadas de TODAS las prendas bordadas; dividir entre el presupuesto de una sola prenda daba porcentajes >100%. Si el denominador es 0 devuelve `0.0`. Más fina que el % por piezas porque detecta prendas a media bordada (4000 de 8000 = 50% aunque `cantidad_bordada=0`). |
| `resumen_avance.por_detalle[]`                            | array       | ⭐ **NUEVO**. Agrupación por cada renglón de la OB: cuánto va, cuánto presupuesto original, % y **quién trabajó ese SKU** (lista de operadores con su aporte). Sirve para pintar el grid "Avance por talla" sin más endpoints.                                                                                                                                                                                                                                                                                    |
| `resumen_avance.por_detalle[].puntadas_porcentaje_avance` | float       | 🆕 % por puntadas calculado POR TALLA/SKU: `puntadas_total / (puntadas_presupuesto × cantidad_programada) × 100`, redondeado a 2 decimales. Misma regla que la global aplicada a un solo renglón. Si el denominador es 0 (`puntadas_presupuesto` o `cantidad_programada` en 0) devuelve `0.0`. La fila sintética "Sin talla/SKU asignado" siempre reporta `0.0`.                                                                                                                                                  |
| `resumen_avance.por_detalle[].operadores[]`               | array       | Suma de `cantidad_bordada` + `puntadas_total` + `puntadas_por_pieza_promedio` agrupado por `usuario_id` para ESE renglón concreto. Ejemplo útil: "María 25pz + Luis 15pz = 40pz talla M = 100%".                                                                                                                                                                                                                                                                                                                  |
| `resumen_avance.puntadas_por_pieza_promedio`              | int         | **NUEVO**. Promedio PONDERADO de `puntadas_por_pieza` en toda la OB: `sum(por_pieza × cantidad) / sum(cantidad)`. 0 si ninguna tanda capturó puntadas por pieza.                                                                                                                                                                                                                                                                                                                                                  |
| `resumen_avance.puntadas_total`                           | int         | **NUEVO**. Suma de TODOS los `avances[].puntadas_total` de la OB. Equivale a `sum(puntadas_por_pieza × pz)` por tanda capturada.                                                                                                                                                                                                                                                                                                                                                                                  |

**Editar encabezado de OB — `PATCH /api/v1/produccion/orden-bordado/{id}/`**

Body mínimo (solo los campos que quieras cambiar; los omitidos se dejan igual):

```json
{
  "estatus_bordado": 3,
  "maquina_asignada": "Barudan 1",
  "proveedor": 27,
  "prioridad": 2,
  "observaciones": "Urgente — cliente pide hoy",
  "usuario_asignado": 5
}
```

- `estatus_bordado` (**7 valores, NO se automatiza — 100% manual**):
  | # | Label
  | - | -----
  | 1 | Sin trabajar _(default al crear)_
  | 2 | Programado
  | 3 | Ponchado
  | 4 | Arreglo
  | 5 | Bordando
  | 6 | Detenido
  | 7 | Finalizado
  (8 = Cancelado legacy — no listar en UI, se mantiene en el enum por registros históricos).
- `proveedor`: **FK id a `/api/v1/terceros/proveedores/`**, nullable. NULL = planta interna. **Validación cross-tenant**: `proveedor.empresa_id` debe ser NULL (catálogo global) o coincidir con la empresa de la OB; si no → `400 {proveedor: ...}`.
- `usuario_asignado`: FK a usuario (jefe reasigna a alguien). Nulo permitido.
- Campos que SIGUEN read-only y se ignoran si los mandas: `folio_bordado`, `empresa`, `sucursal`, `activo`.

**Registrar producción — `POST /api/v1/produccion/bordado-avances/` (AHORA POR TALLA/SKU + PIEZAS × PUNTADAS)**

**Opción recomendada (frontend manda el renglón exacto de la OB + puntadas por pieza):**

```json
{
  "ob": 42,
  "orden_bordado_detalle": 101,
  "cantidad_bordada": 20,
  "puntadas_por_pieza": 8250,
  "puntadas_realizadas": 165000,
  "comentario": "Turno vespertino — sigo con la talla M"
}
```

> Con sólo mandar `orden_bordado_detalle` + `puntadas_por_pieza` el backend hace 4 cosas automáticas:
>
> - ✅ Valida que ese renglón pertenece a la `ob` (si no, 400 `orden_bordado_detalle` no pertenece).
> - ✅ Autocompleta `pedido_detalle_talla` cruzando `pedido_detalle_id + talla_id` del renglón (no tienes que buscarlo tú).
> - ✅ Asigna `usuario = request.user` (ignora el valor aunque lo mandaras).
> - ✅ Calcula **`puntadas_total = puntadas_por_pieza × cantidad_bordada`** = 8250 × 20 = 165,000. Si frontend envía `puntadas_total` manual, se sobreescribe con el cálculo.
>   _Sólo cuando `puntadas_por_pieza = 0` (registros legacy sin capturar) se deja pasar el valor que mande el cliente._

**Opción legacy (compatibilidad, registros sin detalle ni por_pieza):**

```json
{
  "ob": 42,
  "cantidad_bordada": 12,
  "puntadas_realizadas": 99000,
  "comentario": "Producción sin detalle específico"
}
```

- Si `orden_bordado_detalle = null`, en el resumen se agrupa en el renglón "Sin talla/SKU asignado (registro antiguo)" — la suma no se pierde pero no puede atribuirse a una talla.

**Reglas del avance por detalle-talla:**

- **Varios operadores = misma talla/SKU OK**. María POST 25pz talla M, luego Luis POST 15pz talla M: ambos usan el mismo `orden_bordado_detalle=101`; en `resumen_avance.por_detalle[].operadores` aparecen ambos agrupados y el renglón suma 100% cuando completan.
- `cantidad_bordada` no se valida contra la programada (acepta sobreproducción por errores/correcciones/rework).
- `puntadas_realizadas = 0` es permitido si aún no se lee el contador de la máquina.
- `puntadas_por_pieza = 0` se acepta (captura incompleta o históricos).
- `puntadas_total` siempre es fuente de verdad = producto × cantidad; no se modifica después del POST excepto por PATCH manual (supervisor).
- **Para corregir un registro mal capturado**: `DELETE /produccion/bordado-avances/{id}/` (soft delete — desaparece de `avances[]` y de sumatorias).
- **Campos write-once inmutables en update**: `orden_bordado_detalle` y `pedido_detalle_talla`. Si haces PATCH a un avance intentando reasignarlo a otra talla, el backend los descarta (no se puede mover producción de un SKU a otro retroactivamente).

**Control anti-duplicado (HTTP 409 Conflict)**

> Regla SSoT de negocio: no se permite crear más de una **OrdenBordado activa** para el mismo pedido si este ya cubre el 100% de las prendas con `lleva_bordado=True`. Evita doble consumo de folio OB y doble programación en taller.

- **Trigger**: segundo `POST /api/v1/produccion/orden-bordado/onboarding/` con el mismo `pedido` y la primera OB aún activa (no cancelada).
- **Status**: `409 Conflict`.
- **Payload de error extend**:

```json
{
  "err": "Ya existe una orden de bordado activa para este pedido con el 100% de las prendas. Si requiere dividir el bordado, contacte a producción.",
  "orden_bordado_existente": {
    "id": "38",
    "folio": "2026-OB-00001",
    "pedido": 125,
    "estado": "PENDIENTE",
    "url_detalle": "/api/v1/produccion/orden-bordado/38/"
  }
}
```

- **Garantía**: el consecutivo de `SerieFolio` para OrdenesBordado **no se consume** cuando responde 409. Antes del gasto transaccional de folio corre `OrdenBordadoService._validar_contexto` que incluye:
  - Validación **cross-tenant**: `pedido.empresa_id == user.empresa_id` y acceso por `sucursales_permitidas()`; si no, retorna 403/409 según caso y no gasta folio.
  - `buscar_existente_full_match()`: detecta OB activa para el mismo pedido con cobertura 100%.

**Estados y cancelación**: La constraint `uq_orden_bordado_activa_por_pedido` ("una OB activa por pedido") **ya no existe**: se removió en la migración `0026`, gemela de la `0025` que hizo lo propio con Reflejante y OCM, porque impedía la segunda OB parcial sobre el mismo pedido. Hoy un pedido puede tener **varias OBs activas** mientras la suma por línea no exceda `PedidoDetalleTalla.cantidad`.

Lo que controla el cupo ahora:

- **Por línea y por renglón**: `ya_asignado + nuevo <= cantidad_pedido`, contando sólo OBs con `activo=true`. Se valida en dos cortes —por `(pedido_detalle, talla)` y por total del `pedido_detalle`, este último para absorber los renglones con `talla = NULL` que genera el picking—. Excederlo es `400` con `detalles_exceso[]`.
- **409 de pedido completo**: sólo en el POST **sin** `detalles_override` y sólo si el pedido ya está cubierto al 100% **en piezas**. Una OB parcial que toca todas las líneas con cantidades reducidas ya no dispara este 409 (antes sí: la detección contaba renglones, no piezas).
- **Concurrencia**: `OrdenBordadoService.save()` toma un `select_for_update` sobre el renglón de `Pedido` antes de leer lo asignado, de modo que dos POST simultáneos sobre el mismo pedido se serializan en vez de pasar ambos el chequeo de cupo.
- **Cancelación**: cambiar el estatus a `CANCELADO` **no** libera cupo; sólo el soft delete (`activo=false`) lo devuelve, porque el cupo se calcula sobre OBs `activo=true`.

### 8) Orden de Reflejante Onboarding (patrón sencillo / manual)

- **Endpoints CRUD**:
  - `GET /api/v1/produccion/orden-reflejante/` — listado (ligero, con cobertura)
  - `POST /api/v1/produccion/orden-reflejante/` — alta: `201` como `onboarding/` (#1875; antes `200`)
  - `GET /api/v1/produccion/orden-reflejante/{id}/` — detalle
    - **Nuevo**: `pedido_vinculado: {id, folio}`.
- **Endpoints onboarding**:
  - `GET /api/v1/produccion/orden-reflejante/onboarding/`
  - `POST /api/v1/produccion/orden-reflejante/onboarding/`
- **Objetivo**: patrón onboarding idéntico a ÓrdenesBordado y WMS: catálogos precargados para que Next.js muestre selector de pedido + operadores + preview folio.

> **Pendiente por línea**: cada objeto de `detalles[]` incluye `cantidad_asignada` y `cantidad_pendiente` (= `max(0, cantidad_pedido - cantidad_asignada)`) sobre las órdenes activas del pedido, y un pedido sin ninguna línea con saldo **no aparece** en `pedidos`. Misma semántica que el onboarding de Bordado; ver esa sección para el detalle de los renglones con `talla = NULL`.

> **Líneas de muestra (EC-964)**: mismo criterio que Bordado. Una línea de muestra (`producto_nombre_externo` no vacío, sin `producto`) **sin SKU** (sin `variante` ni `sku_muestra`) no se ofrece en el GET ni se acepta en el POST (con `detalles_override` → 400; si el pedido no tiene otra línea → 400 sin consumir folio). **Con SKU** sí: cada línea del GET trae además `sku` (`variante.sku` o, en muestras, `sku_muestra`), `sku_proscai` (código Proscai del producto, con el de la variante como respaldo; `null` en muestras), `producto_cod_proscai` y `variante_cod_proscai` (#1684, como en Bordado) y `producto_nombre_externo` (`null` en catálogo); en muestras `producto_id` y `producto_nombre` vienen `null`. A diferencia de Bordado no trae `existencias`. El POST guarda el renglón de la OR con `producto` nulo (`OrdenReflejanteDetalle.producto` es nullable) y el detalle (`GET .../{id}/`) publica su `sku`. Las líneas de catálogo no cambian.

**GET onboarding — shape**

```json
{
  "pedidos": [
    {
      "id": 125,
      "folio": "PD-000125",
      "cliente": 15,
      "cliente_nombre": "Cliente Demo",
      "sucursal": 1,
      "sucursal_nombre": "Matriz",
      "programado": null,
      "detalles": [
        {
          "pedido_detalle_talla_id": 8821,
          "pedido_detalle_id": 3301,
          "producto_id": 9,
          "producto_nombre": "Chamarra Industrial",
          "talla_id": 4,
          "talla_nombre": "M",
          "color_id": 7,
          "color_nombre": "Azul Marino",
          "cantidad_pedido": 25.0,
          "posicion_sugerida": "ESP",
          "ubicaciones": [
            {
              "codigo": "ESP",
              "ancho_cm": 30,
              "alto_cm": 4,
              "color_reflejante": "AMARILLO"
            }
          ],
          "foto": { "url": "https://.../ref_espalda.jpg" },
          "notas": "Banda reflejante completa en espalda"
        }
      ]
    }
  ],
  "operadores": [{ "id": 8, "nombre": "Juan Pérez" }],
  "preview": {
    "folio_or_sugerido": "OR-20260730-001"
  }
}
```

**Reglas del GET onboarding**

| Campo                                  | Regla                                                                                                                                                              |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `pedidos`                              | Igual que en el onboarding de Bordado (ver esa sección): solo pedidos con al menos una `PedidoDetalleTalla` con `lleva_reflejante=True`, con saldo pendiente, **y ya programados hacia `REFLEJANTE`** (`PATCH /api/v1/ventas/pedidos/{id}/programar/`) — filtro fijo, sin excepción. Scope por la `empresa` activa: superusuario e `is_admin_empresa` ven todas sus sucursales y el resto solo `sucursales_permitidas()`, igual que el POST (#1446). |
| `pedidos[].programado`                 | `{cantidad, fecha, usuario_nombre}` del destino `REFLEJANTE` — nunca `null` aquí, porque sin programación el pedido no aparece (ver fila de arriba). Informativo; no cambia cómo se arma la OR. |
| `pedidos[].detalles`                   | Una fila por combinación `producto + talla + color` del pedido con `lleva_reflejante=True`. `pedido_detalle_talla_id` es el PK que usará el body de POST.          |
| `operadores`                           | `Usuarios` activos de la empresa ordenados por nombre/email.                                                                                                       |
| `preview.folio_or_sugerido`            | Usa SSoT `SerieFolio.preview_siguiente_folio()` (mismo modelo `nucleo.models.SerieFolio`). **Preview SIN consumo** (no gasta folio, no incrementa `folio_actual`). `null` sin serie activa, con el rango agotado o si el cálculo falla; una falla inesperada queda en el log del servidor con la empresa y la sucursal (#1874) en lugar de perderse. |
| Sin empresa / sin sucursales asignadas | Devuelve listas vacías `[]` sin error.                                                                                                                             |

**POST onboarding**

- **Mismo save que `create` tradicional** — usa el `OrdenReflejanteSerializer` estándar.
- Body requerido mínimo: `{ "pedido": 125 }`.
- Opcionales: `prioridad`, `observaciones`, `detalles_override[]`.
- **Sin `detalles_override`** (backwards compat): carga **todas** las `PedidoDetalleTalla` del pedido con `lleva_reflejante=True` al 100% de su cantidad, genera folio OR único y `bulk_create` de `OrdenReflejanteDetalle`.
- **Con `detalles_override[]`**: selector de líneas y cantidades para crear **OR parciales**. Cada renglón tiene `{ "pedido_detalle_talla_id": 8821, "cantidad": 10.0 }`. La suma de todas las ORs activas por línea está limitada por `PedidoDetalleTalla.cantidad` (SSoT).
- Al crear cada detalle se persisten como snapshot los campos escalares: `color`, `tipo_reflejante`, `posicion`, `metros_reflejante` (derivados de `reflejante_config`); **no** se duplica `reflejante_config` completo (vía FK `pedido_detalle` + `talla` la consulta al serializer directamente desde `PedidoDetalleTalla`).
- No depende de WMS ni de un picking existente; se genera completamente desde Producción.

Ejemplo de body con OR parcial:

```json
{
  "pedido": 125,
  "prioridad": 2,
  "observaciones": "Primera mitad para turno A",
  "detalles_override": [
    { "pedido_detalle_talla_id": 8821, "cantidad": 10.0 },
    { "pedido_detalle_talla_id": 8822, "cantidad": 8.0 }
  ]
}
```

**Validaciones del serializer + service sobre `detalles_override[]`**

| Error                                                                                                                                    | HTTP Status                                                                    |
| ---------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------ |
| IDs `pedido_detalle_talla_id` repetidos, inválidos, o que no pertenecen al mismo `pedido` que el body                                    | 400                                                                            |
| `cantidad` no numérica, `<= 0`, o mayor a `PedidoDetalleTalla.cantidad` del renglón del pedido                                           | 400                                                                            |
| Alguna línea enviada tiene `lleva_reflejante=False`                                                                                      | 400                                                                            |
| `detalles_override[]` vacío (no se seleccionó nada)                                                                                      | 400                                                                            |
| Se intenta **crear sin override** una OR para un pedido que ya tiene una activa con el 100% de sus líneas                                | 409 Conflict                                                                   |
| **`ya_asignado + nuevo > disponible`** por alguna línea combinando todas las ORs activas (regla de fraccionamiento seguro)               | 400                                                                            |
| Se envía `detalles_override[]` seleccionando solamente una parte de las líneas y/o cantidades parciales **sin exceder el cupo restante** | Se permite. Se pueden crear múltiples ORs parciales hasta completar el pedido. |

**Respuesta 201 OK**

```json
{
  "id": 22,
  "pedido_folio": "PED-000001",
  "folio_reflejante": "2026-OR-00001",
  "detalles": [
    {
      "id": 41,
      "producto_nombre": "Chamarra Industrial",
      "talla_nombre": "M",
      "color_nombre": "Azul Marino",
      "cantidad": 10.0,
      "tipo_reflejante": "Alto brillo",
      "posicion": "ESP",
      "metros_reflejante": 30,
      "reflejante_config": {
        "ubicaciones": [{ "codigo": "ESP", "ancho_cm": 30 }],
        "foto": { "url": "https://.../ref_espalda.jpg" },
        "notas": "Banda reflejante completa en espalda"
      },
      "ubicaciones": [{ "codigo": "ESP", "ancho_cm": 30 }],
      "foto": { "url": "https://.../ref_espalda.jpg" },
      "notas": "Banda reflejante completa en espalda"
    }
  ]
}
```

> **Fuente de verdad única (SSoT)**: la configuración de reflejante (`ubicaciones`, `foto`, `notas`) **vive solo en `ventas.PedidoDetalleTalla.reflejante_config`**. `OrdenReflejanteDetalle` no la duplica; el serializer la lee haciendo join por `(pedido_detalle_id, talla_id)` → PK única de `PedidoDetalleTalla`. Solo persiste como snapshot los campos escalares `tipo_reflejante` / `posicion` / `metros_reflejante` y `color` para los listados/operaciones del área de taller.

**Control anti-duplicado (HTTP 409 Conflict)**

> Regla SSoT de negocio: solo se dispara 409 cuando intentas **crear sin override** la cobertura 100% y ya existe una OR activa full-match. Cuando usas `detalles_override[]` para parcialidades, 409 no se activa; la protección contra repetir trabajo es el check `ya_asignado + nuevo <= disponible` (HTTP 400 con `detalles_exceso[]`).

- **Trigger**: segundo `POST /api/v1/produccion/orden-reflejante/onboarding/` con el mismo `pedido`, sin `detalles_override`, y la primera OR aún activa (no cancelada).
- **Status**: `409 Conflict`.
- **Payload de error extend**:

```json
{
  "err": "Ya existe una orden de reflejante activa para este pedido con el 100% de las prendas. Si requiere dividir el reflejante, contacte a producción.",
  "orden_reflejante_existente": {
    "id": "22",
    "folio": "2026-OR-00001",
    "pedido": 125,
    "estado": "PENDIENTE"
  }
}
```

Cuando la solicitud de OR parcial sí excede el cupo restante (validación de suma por línea), el error es **HTTP 400** con detalle desglosado:

```json
{
  "err": "No se puede generar la orden de reflejante: una o más líneas exceden la cantidad disponible del pedido.",
  "detalles_exceso": [
    "  - talla_id=4 pedido_detalle_id=3301: pedido=25.0, ya_asignado=15.0, solicitado=15.0, disponible_restante=10.0"
  ]
}
```

- **Garantía**: el consecutivo de `SerieFolio` para OrdenesReflejante **no se consume** cuando responde 409. Antes del gasto transaccional de folio corre `OrdenReflejanteService._validar_contexto` que incluye:
  - Validación **cross-tenant**: `pedido.empresa_id == user.empresa_id` y acceso por `sucursales_permitidas()`; si no, retorna error y no gasta folio.
  - `buscar_existente_full_match()`: detecta OR activa para el mismo pedido con cobertura 100%.
  - `_cantidades_asignadas_por_linea()` + check `ya_asignado + nuevo <= disponible` por cada `(pedido_detalle, talla)`.

**Estados y cancelación**: la protección de cupo se libera **sólo** al dar de baja la OR (soft delete, `activo=false`). Cambiar el estatus a `CANCELADO` **no** libera el pedido por sí solo: la OR sigue `activo=true`, así que sigue consumiendo cupo hasta que la OR previa se dé de baja. Se quitó la constraint `uq_orden_reflejante_activa_por_pedido` de Postgres para permitir múltiples ORs parciales por el mismo pedido; la guardia de consistencia ahora se valida en el service (suma por línea).

### 9) Orden de Corte de Manga Onboarding (patrón sencillo / manual)

- **Endpoints CRUD**:
  - `GET /api/v1/produccion/orden-corte-manga/` — listado (ligero)
  - `POST /api/v1/produccion/orden-corte-manga/` — alta: `201` como `onboarding/` (#1875; antes `200`)
  - `GET /api/v1/produccion/orden-corte-manga/{id}/` — detalle
    - **Nuevo**: `pedido_vinculado: {id, folio}`.
- **Endpoints onboarding**:
  - `GET /api/v1/produccion/orden-corte-manga/onboarding/`
  - `POST /api/v1/produccion/orden-corte-manga/onboarding/`
- **Objetivo**: patrón onboarding idéntico a ÓrdenesBordado/ÓrdenesReflejante y WMS: catálogos precargados para que Next.js muestre selector de pedido + operadores + preview folio.

> **Pendiente por línea**: cada objeto de `detalles[]` incluye `cantidad_asignada` y `cantidad_pendiente` (= `max(0, cantidad_pedido - cantidad_asignada)`) sobre las órdenes activas del pedido, y un pedido sin ninguna línea con saldo **no aparece** en `pedidos`. Misma semántica que el onboarding de Bordado; ver esa sección para el detalle de los renglones con `talla = NULL`.

> **Líneas de muestra (EC-964)**: mismo criterio que Bordado. Una línea de muestra (`producto_nombre_externo` no vacío, sin `producto`) **sin SKU** (sin `variante` ni `sku_muestra`) no se ofrece en el GET ni se acepta en el POST (con `detalles_override` → 400; si el pedido no tiene otra línea → 400 sin consumir folio). **Con SKU** sí: cada línea del GET trae además `sku` (`variante.sku` o, en muestras, `sku_muestra`), `sku_proscai` (código Proscai del producto, con el de la variante como respaldo; `null` en muestras), `producto_cod_proscai` y `variante_cod_proscai` (#1684, como en Bordado) y `producto_nombre_externo` (`null` en catálogo); en muestras `producto_id` y `producto_nombre` vienen `null`. A diferencia de Bordado no trae `existencias`. El POST guarda el renglón de la OCM con `producto` nulo (`OrdenCorteMangaDetalle.producto` es nullable) y el detalle (`GET .../{id}/`) publica su `sku`. Las líneas de catálogo no cambian.

**GET onboarding — shape**

```json
{
  "pedidos": [
    {
      "id": 125,
      "folio": "PD-000125",
      "cliente": 15,
      "cliente_nombre": "Cliente Demo",
      "sucursal": 1,
      "sucursal_nombre": "Matriz",
      "programado": null,
      "detalles": [
        {
          "pedido_detalle_talla_id": 9005,
          "pedido_detalle_id": 3350,
          "producto_id": 11,
          "producto_nombre": "Camisa Térmica",
          "talla_id": 6,
          "talla_nombre": "L",
          "color_id": 3,
          "color_nombre": "Gris Oxford",
          "cantidad_pedido": 40.0,
          "posicion_sugerida": "CM",
          "ubicaciones": [
            {
              "codigo": "CM",
              "largo_cm": 15,
              "tipo_remate": "dobladillo_doble"
            }
          ],
          "foto": { "url": "https://.../corte_manga_ejemplo.jpg" },
          "notas": "Remate doble en dobladillo"
        }
      ]
    }
  ],
  "operadores": [{ "id": 8, "nombre": "Juan Pérez" }],
  "preview": {
    "folio_ocm_sugerido": "OCM-20260730-001"
  }
}
```

**Reglas del GET onboarding**

| Campo                                  | Regla                                                                                                                                                              |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `pedidos`                              | Igual que en el onboarding de Bordado (ver esa sección): solo pedidos con al menos una `PedidoDetalleTalla` con `lleva_corte_manga=True`, con saldo pendiente, **y ya programados hacia `CORTE_MANGA`** (`PATCH /api/v1/ventas/pedidos/{id}/programar/`) — filtro fijo, sin excepción. Scope por la `empresa` activa: superusuario e `is_admin_empresa` ven todas sus sucursales y el resto solo `sucursales_permitidas()`, igual que el POST (#1446). |
| `pedidos[].programado`                 | `{cantidad, fecha, usuario_nombre}` del destino `CORTE_MANGA` — nunca `null` aquí, porque sin programación el pedido no aparece (ver fila de arriba). Informativo; no cambia cómo se arma la OCM. |
| `pedidos[].detalles`                   | Una fila por combinación `producto + talla + color` del pedido con `lleva_corte_manga=True`. `pedido_detalle_talla_id` es el PK que usará el body de POST.         |
| `operadores`                           | `Usuarios` activos de la empresa ordenados por nombre/email.                                                                                                       |
| `preview.folio_ocm_sugerido`           | Usa SSoT `SerieFolio.preview_siguiente_folio()` (mismo modelo `nucleo.models.SerieFolio`). **Preview SIN consumo** (no gasta folio, no incrementa `folio_actual`). `null` sin serie activa, con el rango agotado o si el cálculo falla; una falla inesperada queda en el log del servidor con la empresa y la sucursal (#1874) en lugar de perderse. |
| Sin empresa / sin sucursales asignadas | Devuelve listas vacías `[]` sin error.                                                                                                                             |

**POST onboarding**

- **Mismo save que `create` tradicional** — usa el `OrdenesCorteMangaSerializer` estándar.
- Body requerido mínimo: `{ "pedido": 125 }`.
- Opcionales: `prioridad`, `observaciones`, `detalles_override[]`.
- **Sin `detalles_override`** (backwards compat): carga **todas** las `PedidoDetalleTalla` del pedido con `lleva_corte_manga=True` al 100% de su cantidad, genera folio OCM único y `bulk_create` de `OrdenCorteMangaDetalle`.
- **Con `detalles_override[]`**: selector de líneas y cantidades para crear **OCM parciales**. Cada renglón tiene `{ "pedido_detalle_talla_id": 9005, "cantidad": 20.0 }`. La suma de todas las OCMs activas por línea está limitada por `PedidoDetalleTalla.cantidad` (SSoT).
- Al crear cada detalle se persisten como snapshot: `color` y `configuracion` (JSON copiado de `corte_manga_config` de la PDT, por compatibilidad histórica del modelo); el serializer de detalle además lee `corte_manga_config` directamente desde `PedidoDetalleTalla` y hace merge con el `configuracion` del detalle para garantizar SSoT.
- No depende de WMS ni de un picking existente; se genera completamente desde Producción.

Ejemplo de body con OCM parcial:

```json
{
  "pedido": 125,
  "prioridad": 3,
  "observaciones": "Entrega parcial para tienda Matriz",
  "detalles_override": [{ "pedido_detalle_talla_id": 9005, "cantidad": 20.0 }]
}
```

**Validaciones del serializer + service sobre `detalles_override[]`**

| Error                                                                                                                                    | HTTP Status                                                                     |
| ---------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------- |
| IDs `pedido_detalle_talla_id` repetidos, inválidos, o que no pertenecen al mismo `pedido` que el body                                    | 400                                                                             |
| `cantidad` no numérica, `<= 0`, o mayor a `PedidoDetalleTalla.cantidad` del renglón del pedido                                           | 400                                                                             |
| Alguna línea enviada tiene `lleva_corte_manga=False`                                                                                     | 400                                                                             |
| `detalles_override[]` vacío (no se seleccionó nada)                                                                                      | 400                                                                             |
| Se intenta **crear sin override** una OCM para un pedido que ya tiene una activa con el 100% de sus líneas                               | 409 Conflict                                                                    |
| **`ya_asignado + nuevo > disponible`** por alguna línea combinando todas las OCMs activas (regla de fraccionamiento seguro)              | 400                                                                             |
| Se envía `detalles_override[]` seleccionando solamente una parte de las líneas y/o cantidades parciales **sin exceder el cupo restante** | Se permite. Se pueden crear múltiples OCMs parciales hasta completar el pedido. |

**Respuesta 201 OK**

```json
{
  "id": 14,
  "pedido_folio": "PED-000001",
  "folio_ocm": "2026-OCM-00001",
  "detalles": [
    {
      "id": 30,
      "producto_nombre": "Camisa Térmica",
      "talla_nombre": "L",
      "color_nombre": "Gris Oxford",
      "cantidad": 20.0,
      "corte_manga_config": {
        "ubicaciones": [{ "codigo": "CM", "largo_cm": 15 }],
        "foto": { "url": "https://.../corte_manga_ejemplo.jpg" },
        "notas": "Remate doble en dobladillo"
      },
      "ubicaciones": [{ "codigo": "CM", "largo_cm": 15 }],
      "foto": { "url": "https://.../corte_manga_ejemplo.jpg" },
      "notas": "Remate doble en dobladillo"
    }
  ]
}
```

> **Fuente de verdad única (SSoT)**: la configuración de corte de manga (`ubicaciones`, `foto`, `notas`) **vive solo en `ventas.PedidoDetalleTalla.corte_manga_config`**. El helper `get_corte_manga_config` del serializer hace merge con `OrdenCorteMangaDetalle.configuracion` (campo snapshot existente) para preservar compatibilidad con OCMs antiguas; los datos canonicales siguen siendo la PDT.

**Control anti-duplicado (HTTP 409 Conflict)**

> Regla SSoT de negocio: solo se dispara 409 cuando intentas **crear sin override** la cobertura 100% y ya existe una OCM activa full-match. Cuando usas `detalles_override[]` para parcialidades, 409 no se activa; la protección contra repetir trabajo es el check `ya_asignado + nuevo <= disponible` (HTTP 400 con `detalles_exceso[]`).

- **Trigger**: segundo `POST /api/v1/produccion/orden-corte-manga/onboarding/` con el mismo `pedido`, sin `detalles_override`, y la primera OCM aún activa (no cancelada).
- **Status**: `409 Conflict`.
- **Payload de error extend**:

```json
{
  "err": "Ya existe una orden de corte de manga activa para este pedido con el 100% de las prendas. Si requiere dividir el corte, contacte a producción.",
  "orden_corte_manga_existente": {
    "id": "14",
    "folio": "2026-OCM-00001",
    "pedido": 125,
    "estado": "PENDIENTE"
  }
}
```

Cuando la solicitud de OCM parcial sí excede el cupo restante (validación de suma por línea), el error es **HTTP 400** con detalle desglosado:

```json
{
  "err": "No se puede generar la orden de corte de manga: una o más líneas exceden la cantidad disponible del pedido.",
  "detalles_exceso": [
    "  - talla_id=6 pedido_detalle_id=3350: pedido=40.0, ya_asignado=25.0, solicitado=20.0, disponible_restante=15.0"
  ]
}
```

- **Garantía**: el consecutivo de `SerieFolio` para OrdenesCorteManga **no se consume** cuando responde 409. Antes del gasto transaccional de folio corre `OrdenCorteMangaService._validar_contexto` que incluye:
  - Validación **cross-tenant**: `pedido.empresa_id == user.empresa_id` y acceso por `sucursales_permitidas()`; si no, retorna error y no gasta folio.
  - `buscar_existente_full_match()`: detecta OCM activa para el mismo pedido con cobertura 100%.
  - `_cantidades_asignadas_por_linea()` + check `ya_asignado + nuevo <= disponible` por cada `(pedido_detalle, talla)`.

**Estados y cancelación**: la protección de cupo se libera **sólo** al dar de baja la OCM (soft delete, `activo=false`). Cambiar el estatus a `CANCELADO` **no** libera el pedido por sí solo: la OCM sigue `activo=true`, así que sigue consumiendo cupo hasta que la OCM previa se dé de baja. Se quitó la constraint `uq_orden_corte_manga_activa_por_pedido` de Postgres para permitir múltiples OCMs parciales por el mismo pedido; la guardia de consistencia ahora se valida en el service (suma por línea).

### Pedidos con Producción Especial (muestras)

Para que producción vea qué pedidos traen muestras/renglones sin SKU de catálogo (`producto_nombre_externo`), sin cargar el resto del pedido, y pueda darles SKU + lista de materiales sin salir de la pantalla.

- **Listar**: `GET /api/v1/produccion/pedidos-especiales/` — solo pedidos con al menos una línea especial (`PedidoDetalleTalla.requiere_produccion=True`) **Y** con `clasificacion` **Y** `fecha_confirmacion` ya puestos por mesa de control (`PATCH /api/v1/ventas/pedidos/{id}/`, ver "Clasificar pedido"). Filtro fijo, sin excepción: un pedido con muestra pero sin clasificar/confirmar **no aparece**, aunque la línea ya tenga `requiere_produccion=True` — mesa de control debe procesarlo primero para que producción tenga un compromiso de entrega real sobre el que planear. Respuesta ligera: `id`, `folio`, `cliente_nombre`, `clasificacion`, `fecha_confirmacion`.
- **Detalle**: `GET /api/v1/produccion/pedidos-especiales/{id}/` — igual que el listado, más `detalles[]` con **solo** las líneas/tallas especiales (nunca las líneas de catálogo normales del mismo pedido, ni precios). Cada detalle trae `producto_nombre_externo`, `color_nombre`, **`categoria_producto`** (`{id, nombre} | null`, la que capturó ventas en la línea de la cotización), **`sku_prefijo`** (`"MP{id}"`) y por talla: `cantidad`, **`sku_produccion`** (string o `null`), **`sku_siguiente`** (el SKU que se generará; `null` si ya tiene, si la línea no tiene color o si su color no tiene `codigo` — el front lo arma como `{sku_prefijo}-{color.codigo}-{talla}` **en mayúsculas** al elegir color), **`aplica_catalogo`** (bool) y **`sku_catalogo`** (`string | null`, el SKU de catálogo si la talla ya se dio de alta) y los flags/config de bordado, reflejante, corte de manga y cambio de talla. Las tallas de cada línea van de chica a grande (el orden canónico de EC-1080; antes por `id`, #1828).
- Un pedido sin líneas especiales, o sin clasificar/confirmar, responde `404` en el detalle (no existe para este endpoint, aunque exista como pedido normal).

**Alta de SKU + BOM en un solo paso**: `POST /api/v1/produccion/pedidos-especiales/{id}/variante-onboarding/`

- Gateado a departamento Producción (o superuser/admin_empresa) — mismo patrón que la ruta crítica de OP.
- Pedido **cancelado** (`estatus = 5`): `400 {"pedido": "El pedido está CANCELADO; no se pueden generar SKU de producción."}`, sin escribir nada. El pedido sigue apareciendo en los `GET`.
- Body: `{"pedido_detalle_id": 123, "color": 7, "materia_prima_detalle": [{"componente": 45, "cantidad": "1.50", "unidad": 3, "desperdicio": "5.00", "obligatorio": true}]}`. La lista de materiales se captura **una sola vez** y se replica en el BOM de cada talla, salvo lo que cambie `cantidad_por_talla`. Cada `componente` debe ser de la empresa del usuario: uno de otra empresa responde `400` en `materia_prima_detalle[i].componente` (mismo mensaje que un id inexistente) y no se crea nada.
- **Consumo por talla** (opcional): cada renglón de `materia_prima_detalle` puede traer `cantidad_por_talla`. Es un objeto: la llave es el `id` de `detalles[].tallas[]` del detalle del pedido especial (`PedidoDetalleTalla`) y el valor, la cantidad de esa talla. Ejemplo: `{"componente": 55, "cantidad": "1.20", "desperdicio": "5.00", "cantidad_por_talla": {"901": "1.60", "902": "1.75"}}`.
  - Cada talla usa su cantidad; la que no venga usa `cantidad`.
  - `"0"` deja ese material fuera del BOM de esa talla, por ejemplo un refuerzo que solo llevan las tallas extra.
  - Valores: mismas reglas que `cantidad` (2 decimales, 12 dígitos) y sin negativos.
  - Sin `cantidad_por_talla`, todas las tallas llevan lo mismo, como antes.
  - En un reintento incremental cada talla pendiente usa la suya. Se puede reenviar el mapa completo: los ids de tallas que ya tienen SKU se ignoran.
  - Una llave que no es talla de la línea, que no es un id o con una cantidad inválida responde `400` en el renglón del material, con todos los mensajes en `cantidad_por_talla`: `{"materia_prima_detalle": {"1": {"cantidad_por_talla": ["No es talla de esta línea: 999."]}}}` o, con el nombre de la talla, `["Talla 6XG: Asegúrese de que no haya más de 2 decimales."]`.
  - Una talla que se quedaría sin materiales (todos sus consumos en `0`) responde `400 {"materia_prima_detalle": ["La talla 6XG se quedaría sin materiales: todos sus consumos están en 0."]}`.
  - En ningún caso de error se crea nada.
- **Cálculo por talla**: la pre-orden y la OP usan el BOM de cada talla.
  - Pre-orden: el requerido de cada material es Σ (piezas de la talla × cantidad del BOM de esa talla × (1 + desperdicio/100)).
  - OP: cada renglón (una talla) se calcula con su propio BOM. `productos[].habilitacion` es Σ piezas × cantidad, sin desperdicio; `habilitacion_con_desperdicio` aplica además el desperdicio, con la misma fórmula que el consumo real.
- Crea una `catalogo.VarianteProductoProduccion` (SKU server-generado, formato `MP{pedido_detalle_id}-{color.codigo}-{talla.nombre}`) **por cada talla con cantidad** de esa línea, cada una con su propia `ListaMaterialBom`. Vive en tabla separada del catálogo real (`productos`/`variantes_producto`) — no aparece en listados ni búsquedas de catálogo. Cada variante en la respuesta trae `aplica_catalogo` y `sku_catalogo`.
- **`alta_catalogo: true`** (opcional, checkbox "Dar de alta en catálogo"): en la misma transacción crea también el `Producto` de catálogo (categoría de la línea, código consecutivo de la categoría — preview con `GET /api/v1/catalogo/producto/siguiente-codigo/?categoria_producto=`, Producto Terminado, precio de la línea) y una `ProductoVariante` por talla (SKU `{codigo}-{color.codigo}-{talla}`, precio de la talla). Así tiene existencias y se vende como producto normal. La respuesta trae `sku_catalogo` y `aplica_catalogo: true`. El BOM de cada talla queda ligado también al SKU de catálogo (`ListaMaterialBom.producto_variante`), así sale en Nueva OP (`producto-variante?con_bom=true`) y en movimientos de inventario. Si la línea ya tiene `Producto` de catálogo (alta incremental), las tallas nuevas cuelgan del mismo. Sin categoría en la línea, con una categoría sin tallas configuradas (#927), con tallas que no son de la categoría o con el SKU ya existente en la empresa → `400 {"alta_catalogo": ...}`; categoría sin códigos disponibles → `400 {"categoria_producto": ...}`. En ningún caso se crea nada.
- La línea cuyo color no tiene `codigo` responde `400 {"pedido_detalle_id": "El color de la línea no tiene código para generar el SKU; …"}`. Todos los SKU (producción y catálogo) se guardan en mayúsculas.

**Consumo por talla de una línea con SKU**: `GET` / `PATCH /api/v1/produccion/pedidos-especiales/{id}/consumo-por-talla/`

- Para ver y corregir el consumo de cada talla de una línea que ya tiene SKU, con la misma tira de tallas del alta y sin entrar talla por talla al módulo de BOM. Lee y cambia el BOM vigente de cada talla: el activo más reciente de su SKU, el mismo que toma el alta de la OP.
- `GET ?pedido_detalle_id=123` (obligatorio; sin él, `400 {"pedido_detalle_id": ["Este parámetro es obligatorio."]}`). Mismos códigos de lectura que el detalle del pedido especial. Una línea que no es especial de ese pedido responde `400 {"pedido_detalle_id": ["No es una línea de producción especial de este pedido."]}`.

```json
{
  "pedido_detalle_id": 123,
  "tallas": [
    {"id": 901, "talla_nombre": "2XCH", "cantidad": 2, "sku_produccion": "MP123-MAR-2XCH", "op_folios": [], "editable": true},
    {"id": 903, "talla_nombre": "6XG", "cantidad": 4, "sku_produccion": "MP123-MAR-6XG", "op_folios": ["OP-00045"], "editable": false},
    {"id": 904, "talla_nombre": "7XG", "cantidad": 2, "sku_produccion": null, "op_folios": [], "editable": false}
  ],
  "materia_prima_detalle": [
    {"componente": 55, "componente_variante": null, "componente_variante_sku": null, "componente_variante_color": null,
     "componente_nombre": "Tela", "unidad": 3, "unidad_clave": "MTR", "desperdicio": "10.00",
     "cantidad_por_talla": {"901": "1.00", "903": "1.75"}}
  ]
}
```

  - `materia_prima_detalle`: una fila por material y color (`componente_variante`, MP fase 1; `null` sin color). En el `PATCH`, `componente_variante` (opcional, `null` por omisión) elige la fila del material con ese color.
  - `tallas`: todas las de la línea, de chica a grande (el orden canónico de EC-1080; antes por id, #1828). `cantidad_por_talla` es un objeto por `id` de talla: para mostrarlo en ese orden, recorre `tallas`.
    - `op_folios`: las OP no canceladas ni dadas de baja en las que ya está la talla, por su SKU de producción o, si se dio de alta en catálogo, por su BOM.
    - `editable`: la talla tiene SKU con BOM activo y no está en ninguna OP.
  - `materia_prima_detalle`: un renglón por material de la línea, en el orden en que se capturaron.
    - `cantidad_por_talla` trae todas las tallas con BOM; `"0.00"` = el material no va en esa talla. Si el material está dos veces en el BOM de una talla, trae la suma.
    - `desperdicio` es `null` si cambia entre tallas.
- `PATCH` con la forma de `cantidad_por_talla` del alta: `{"pedido_detalle_id": 123, "materia_prima_detalle": [{"componente": 55, "cantidad_por_talla": {"901": "1.10", "902": "0"}}]}`.
  - Por material, solo las tallas que cambian. Un valor igual al actual no cuenta como cambio: se puede reenviar la tira completa, también con las tallas que ya están en una OP.
  - `"0"` quita el material del BOM de esa talla. Un valor mayor que 0 en una talla que no lo tenía lo agrega, con la unidad, el desperdicio y `obligatorio` de su primer renglón en la línea.
  - Solo materiales que ya están en el BOM de la línea; uno nuevo se agrega en el módulo de BOM.
  - Valores: mismas reglas que en el alta (2 decimales, 12 dígitos, sin negativos).
  - Mismo gate que `variante-onboarding`: Producción, admin de empresa o superusuario; si no, `400 {"permiso": ...}`. Un pedido cancelado o dado de baja responde `400 {"pedido": [...]}`.
  - Al guardar recalcula la pre-orden del pedido y responde `200` con la matriz ya corregida, la misma del `GET`.
  - Una talla que ya está en una OP no cambia: la OP calcula su habilitación con el BOM de la talla cada vez que se consulta. Una OP cancelada no bloquea. Usa el mismo candado que `crear-op`: si nace una OP al mismo tiempo, el `PATCH` espera y ya la ve. El módulo de BOM (`lista-material`, `bom-detalle`) no tiene este bloqueo.
  - Errores: `400` en el renglón del material (`materia_prima_detalle.N`), con todos sus mensajes. Con cualquier error no se cambia nada.
    - `componente`: `["El material no está en el BOM de esta línea; agrégalo desde el módulo de BOM."]`, o `Material repetido (renglón N)…` si el material viene dos veces.
    - `cantidad_por_talla`: `"No es talla de esta línea: 999."`, `"Talla 7XG: todavía no tiene SKU; dala de alta primero."`, `"Talla 6XG: su SKU no tiene BOM activo."`, `"Talla 6XG: ya está en la OP OP-00045; su consumo ya no se puede cambiar."`, `"Talla XG: el material está 2 veces en su BOM; corrígelo en el módulo de BOM."`, `"Indica al menos una talla."` y los del valor, con el nombre de la talla (`"Talla 2XCH: Asegúrese de que no haya más de 2 decimales."`).
    - Una talla que se quedaría sin materiales: `400 {"materia_prima_detalle": ["La talla 2XCH se quedaría sin materiales: todos sus consumos están en 0."]}`.

**Alta en catálogo de SKU ya generados**: `POST /api/v1/produccion/pedidos-especiales/{id}/alta-catalogo/`

- Para líneas que generaron sus SKU de producción **sin** `alta_catalogo`. Mismo gate que `variante-onboarding`.
- Body: `{"pedido_detalle_id": 123}`. Crea (o reutiliza) el `Producto` de la línea y una `ProductoVariante` por cada SKU de producción con `aplica_catalogo=false`, y liga su BOM al SKU de catálogo.
- `201`: lista de variantes (`id`, `sku`, `nombre`, `talla_nombre`, `aplica_catalogo: true`, `sku_catalogo`, `pedido_detalle`).
- `400 {"pedido_detalle_id": ...}` si la línea no es de muestra del pedido o ya no tiene SKU pendientes; mismos `400` de categoría y SKU que `alta_catalogo`.
- **`color`** (id de `Color` activo, opcional en el contrato): el SKU usa el color de la línea (`PedidoDetalle.color`).
  - Línea **sin** color: `color` es obligatorio (`400 {"color": ...}` si falta). Se guarda en la línea en la misma transacción que los SKU y BOM; si algo falla, la línea queda sin color.
  - Línea **con** color: se puede omitir o mandar el mismo (aunque ese color esté hoy inactivo); uno distinto responde `400 {"color": ...}` y no crea nada. El color de la línea nunca se reemplaza desde aquí.
  - Un `color` del body inexistente, inactivo (`"El color seleccionado está inactivo."`) o sin `codigo` (`"El color seleccionado no tiene código para generar el SKU."`) responde `400` en `color`.
  - Si el color que **ya tiene la línea** no tiene `codigo`: `400 {"pedido_detalle_id": "El color de la línea no tiene código para generar el SKU; complétalo en el catálogo de colores."}`. Se corrige en el catálogo, no mandando otro color.
  - Tras el alta, el `GET` del detalle muestra ese color en `color_nombre` de la línea.
- El `nombre` de cada variante es `producto_nombre_externo` de la línea, copiado tal cual si cabe en el campo. Si excede el `max_length` de `VarianteProductoProduccion.nombre` (hoy 150; el código lo lee del modelo), se recorta a ese largo y se quitan los espacios y separadores (`- _ , ; : . / |`) que el corte deje al final. El texto de la línea no se modifica.
- Si la línea ya tiene algún SKU generado, responde `400 {"pedido_detalle_id": "Esta línea ya tiene SKU(s) de producción generados."}` sin tocar nada (no hay merge; es alta única). Este chequeo va **antes** que cualquier validación de `color`: un reintento con otro color recibe este error, no el de color.
- Dos altas simultáneas de la misma línea se serializan (la línea se bloquea durante el alta): la segunda recibe ese mismo `400`, no un `500`.
- Tras esto, el `GET` del detalle refleja `sku_produccion` en cada talla sin consultas extra.

**Vincular SKU de muestra al pedido (mesa de control, un clic)**: `POST /api/v1/ventas/pedidos/{id}/vincular-sku-muestra/`

- Gateado a mesa de control. Body: `{"pedido_detalle_talla_id": 456}`.
- Copia el `sku` de la `VarianteProductoProduccion` ya generada (por `variante-onboarding`) a `PedidoDetalleTalla.sku_muestra` — **no** crea nada nuevo, no toca `producto_nombre_externo` (sigue siendo muestra). Si hay cotización de origen, refleja el mismo SKU en la `CotizacionDetalleTalla` equivalente (match por producto/talla y el color del pedido o, si la cotización no tiene color, sin color; no bloquea si no encuentra una, y `cotizacion_actualizada` lo indica).
- Sin SKU de producción generado todavía para esa talla: `400 {"pedido_detalle_talla_id": "Esta talla no tiene SKU de producción generado todavía."}`.
- `sku_muestra` ya viaja en `PedidoDetalleTallaSerializer`/`CotizacionDetalleTallaSerializer` (son `fields='__all__'`) — no hace falta un GET aparte para leerlo tras vincular.
- Para saber **antes** del clic qué tallas ya tienen SKU de producción: `detalles[].tallas[].sku_produccion` en `GET /api/v1/ventas/pedidos/{id}/` (ver ese endpoint).
- `400` también con id no numérico, pedido cancelado o línea que ya no es muestra. Las dos escrituras van en una transacción.
- Respuesta (`200`): `{"pedido_detalle_talla_id": 456, "sku_muestra": "MP123-AZL-M", "cotizacion_actualizada": true}`.

---

## 📦 WMS - Picking

### 1) Onboarding de Picking

- **Endpoint**: `GET /api/v1/wms/pickings/onboarding/`
- **Permiso (EC-987)**: `C-WMS-PICKING`, el código de "Nuevo surtido" en el frontend, también en `HEAD`. Superusuario y admin de empresa pasan siempre; sin el código → `403 {"detail": "No tienes permiso para esta acción (C-WMS-PICKING)."}`. `R-WMS-PICKING` no basta.
- **Paso 2 sin catálogos (EC-987)**: con `?pedido=` y `vista=detalle`, la respuesta trae solo `almacen_origen`, `almacen_destino`, `header`, `pedido` y `picking_detalle`. No trae `pedidos`, `operadores`, `almacenes`, `almacenes_origen`, `almacenes_destino` ni sus `*_truncado`. `almacen_origen` y `almacen_destino` son los pedidos por query param (o la sugerencia si no se mandan), con su `nombre`: para mostrar el destino elegido en el paso 1, manda `almacen_destino`. Sin `?pedido=`, o con otro valor de `vista`, no cambia nada.
- **Solo pedidos programados**: `pedidos` trae únicamente los que mesa de control ya programó (`PATCH /ventas/pedidos/{id}/programar/`). Un `POST` con un pedido sin programar → `400 {"pedido": "El pedido no está programado; prográmalo antes de surtirlo."}`.
- **Mismo conjunto que `surtido-pedidos/?por_surtir=1`** (EC-988): `pedidos` sale de la misma expresión (activo, estatus 3 o 4, programado, no retenido y con alguna talla surtible pendiente), aquí con tope `pedidos_limit` (50 por omisión, máximo 500) y `pedidos_truncado`. Para listar sin tope, paginado y con filtros, usar `surtido-pedidos` (ver _WMS - Avance de surtido por pedido_).
- **Selector de pedidos (EC-1096)**: `GET /api/v1/wms/pickings/onboarding/pedidos/` sirve los mismos pedidos que `pedidos`, sin el tope de 50 y con búsqueda en servidor. Mismo permiso (`C-WMS-PICKING`), alcance y orden (`-id`). Contrato de los `selector/`: `q` (folio; cliente por nombre del catálogo y por nombre, razón social y RFC guardados en el pedido; con dígitos, con o sin `#`, también el `id` del pedido, #1864), `limit` (50 por omisión, máx. 500), `offset` e `ids`, siempre `{count, next, previous, results}`. Fila: `{id, folio, cliente, cliente_nombre, sucursal, sucursal_nombre, programaciones: [{destino, cantidad, comentarios, surtido, pendiente}], elegible}` (sin `almacen_sugerido`, que trae el paso 2). `ids` resuelve lo ya elegido como en Producción: sin `q` ni la elegibilidad, dentro del alcance y sin los dados de baja (los cancelados sí salen), los no elegibles al final con `elegible: false`. `pedidos_limit` y `pedidos_truncado` del onboarding no cambian.
- **`cliente_nombre` (#1870)**: en `pedidos`, en `pedido` (con `?pedido=`) y en `onboarding/pedidos/` es el nombre congelado en el pedido (el de Ventas y `surtido-pedidos/`) y, sólo si está vacío o en blanco, el del catálogo; sin espacios a los lados. Antes era siempre el del catálogo. Mismas consultas.
- **Paso 1 sin pedidos (EC-1097)**: con `?vista=catalogos` la respuesta es la de siempre sin `pedidos` ni `pedidos_truncado` (y sin sus consultas): `operadores`, `almacenes`, `almacenes_origen`, `almacenes_destino` con sus `*_truncado`, `almacen_origen`, `almacen_destino`, `header`, `pedido` (`null`) y `picking_detalle` (`[]`). Los pedidos se piden a `onboarding/pedidos/`. `almacen_origen`/`almacen_destino` por query param se siguen resolviendo. Con `pedido` (o `pedido_id`) → `400 {"vista": [...]}`.
- **Hacia dónde surtir**: cada pedido trae `programaciones: [{destino, cantidad, comentarios, almacen_sugerido}]`, tanto en el listado `pedidos[]` como en `pedido` (con `?pedido=`); para un mismo pedido ambas respuestas traen lo mismo. `almacen_sugerido` es `{id, nombre}` o `null` (ver _Regla de sugerencia de almacenes_ abajo). Front: mostrarlo como pista junto al selector de almacén destino, p. ej. "Programado: APARTADO · 4 pzs → APARTADOS".
- **Orden de `picking_detalle` (#1828)**: por línea del pedido (`pedido_detalle`, en el orden de siempre) y, dentro de cada una, tallas de chica a grande (2XCH, XCH, CH, M, G, XG, 2XG…, el orden canónico de EC-1080, por `talla_nombre`); sin talla, al final. Solo cambia el orden de la respuesta.
- **Objetivo (rediseño v2: _Tracker de prendas por pedido_)**: dar al frontend todo lo necesario para preparar un surtido parcial o total mediante un flujo onboarding de 4 pasos. El **picking** es el documento que _rastrea la ruta física_ de las prendas del pedido:
  - `almacen_origen` → de dónde se toman las prendas.
  - `almacen_destino` → hacia qué estación/almacén se envían (seleccionable **libremente**).
  - Las cantidades `cantidad_asignada` / `cantidad_surtida` alimentan los dashboards de `% surtido del pedido` y `% avance de órdenes de trabajo` vinculadas al mismo pedido.
  - El **GET** solo lee: no crea transferencias ni mueve inventario. El **POST** sobre la misma URL sí: crea una transferencia (folio TR) que mueve `Existencia` de origen a destino (ver _2) Crear Picking desde Onboarding_).

**Flujo onboarding**

1. Seleccionar el **pedido** (catálogo `pedidos`).
2. Seleccionar **almacén origen** de la lista filtrada `almacenes_origen` (solo almacenes con `permite_salida=True`).
3. Seleccionar **almacén destino** de la lista filtrada `almacenes_destino` (almacenes con `permite_entrada=True`, salvo el _fallback_ descrito abajo). Si no se envía query param, se sugiere `APARTADOS` como convención (solo si está `ACTIVO` y con `permite_entrada`), pero **ya no es obligatorio**: el operador puede cambiarlo en el selector.
4. Vista previa del encabezado (`header` con fecha sugerida, folio preview y **`tracker` KPIs del pedido**) + líneas con **existencia disponible** para picking parcial y flags de órdenes de trabajo (bordado / reflejante / corte de manga).

**Query params**

| Param                                    | Requerido | Descripción                                                                             |
| ---------------------------------------- | --------- | --------------------------------------------------------------------------------------- |
| `pedido` / `pedido_id`                   | No        | Activa la precarga del pedido y sus líneas de talla.                                    |
| `almacen_origen` / `almacen_origen_id`   | No        | Preselecciona el almacén de origen; usado para calcular existencia disponible.          |
| (listado)                               | —         | Solo pedidos activos, estatus 3/4, programados y **con algo pendiente por surtir** (talla con producto y cantidad > asignada). El alta (POST) rechaza con 400 un pedido inactivo o fuera de estatus 3/4. |
| `pedidos_limit`                         | No        | Tope del listado `pedidos` (default 50, máx. 500). La respuesta trae `pedidos_truncado: true` si quedaron pedidos fuera. |
| `almacen_destino` / `almacen_destino_id` | No        | Preselecciona el almacén destino. Si no se envía: el almacén al que apuntan las programaciones del pedido cuando es uno solo (y no es el origen pedido); si no, `APARTADOS`. |
| `vista`                                  | No        | `detalle`, con `pedido`: sin los catálogos del paso 1 (EC-987). Otro valor se ignora. |

Un id no numérico o `<= 0` en cualquiera de los tres es `400` con la clave del parámetro; un `almacen_origen`/`almacen_destino` inexistente o fuera de alcance también es `400` (`"Almacén no encontrado o sin acceso."`), igual que `pedido`.

**Regla de sugerencia de almacenes**

Toda sugerencia del GET (`programaciones[].almacen_sugerido`, `almacen_destino` y `almacen_origen` cuando no llegan por query param) se busca en la empresa y sucursal **del pedido** y solo entre almacenes `estatus = "ACTIVO"` con el flag que el POST exige; si no hay candidato, llega `null`.

| Sugerencia                          | Candidatos                                                                                                  | Empate                        |
| ----------------------------------- | ----------------------------------------------------------------------------------------------------------- | ----------------------------- |
| `almacen_sugerido` de `APARTADO`    | Nombre `APARTADOS` (sin distinguir mayúsculas), `ACTIVO`, `permite_entrada=True`.                           | Menor `id`.                   |
| `almacen_sugerido` de `BORDADO`     | Nombre `BORDADOS` (sin distinguir mayúsculas), `ACTIVO`, `permite_entrada=True`.                            | Menor `id`.                   |
| `almacen_sugerido` de otro destino  | `EMBARQUE` → `EMBARQUE`, `CORTE_MANGA` → `CORTE DE MANGA`, `REFLEJANTE` → `REFLEJANTES`; `ACTIVO`, `permite_entrada=True`. | Menor `id`. |
| `almacen_destino`                   | El de las programaciones del pedido si es uno solo (y no es el origen pedido); si no, el de `APARTADO`.      | Menor `id`.                   |
| `almacen_origen`                    | `ACTIVO`, `permite_salida=True`, nunca un almacén llamado `APARTADOS` o `EMBARQUE` ni el destino. Sin candidato: `null`. | Menor `id`. |

En el listado, `almacen_sugerido` se resuelve con una sola consulta para todas las sucursales de los pedidos devueltos (hasta 50), no una por pedido. Un `almacen_origen`/`almacen_destino` enviado por query param al que el usuario tiene acceso se devuelve tal cual, sin esta regla; uno sin acceso es `400`.

**Ejemplo**

- `GET /api/v1/wms/pickings/onboarding/?pedido_id=125&almacen_origen=3&almacen_destino=28`

**Respuesta resumida**

```json
{
  "pedidos": [
    {
      "id": 125,
      "folio": "PD-000125",
      "cliente": 15,
      "cliente_nombre": "Cliente Demo",
      "sucursal": 1,
      "sucursal_nombre": "Matriz",
      "programaciones": [
        { "destino": "APARTADO", "cantidad": 4, "comentarios": "", "almacen_sugerido": { "id": 10, "nombre": "APARTADOS" } },
        { "destino": "BORDADO", "cantidad": 2, "comentarios": "Logo pecho", "almacen_sugerido": null }
      ]
    }
  ],
  "pedidos_truncado": false,
  "operadores": [{ "id": 8, "nombre": "Juan Perez" }],
  "operadores_truncado": false,
  "almacenes_truncado": false,
  "almacenes_origen_truncado": false,
  "almacenes_destino_truncado": false,
  "almacenes": [
    {
      "id": 3,
      "codigo": "PT-MTY",
      "nombre": "Almacén PT Monterrey",
      "sucursal": 1,
      "tipo_almacen": "PT",
      "permite_entrada": true,
      "permite_salida": true,
      "permite_transferencia": true
    },
    {
      "id": 28,
      "codigo": "PROC-BORD",
      "nombre": "Estación de Bordado (PROCESO)",
      "sucursal": 1,
      "tipo_almacen": "PROCESO",
      "permite_entrada": true,
      "permite_salida": true,
      "permite_transferencia": true
    },
    {
      "id": 10,
      "codigo": "APTOS",
      "nombre": "APARTADOS",
      "sucursal": 1,
      "tipo_almacen": "PT",
      "permite_entrada": true,
      "permite_salida": false,
      "permite_transferencia": false
    }
  ],
  "almacenes_origen": [
    { "id": 3, "codigo": "PT-MTY", "nombre": "Almacén PT Monterrey", ... }
  ],
  "almacenes_destino": [
    { "id": 28, "codigo": "PROC-BORD", "nombre": "Estación de Bordado (PROCESO)", ... },
    { "id": 10, "codigo": "APTOS", "nombre": "APARTADOS", ... }
  ],
  "almacen_origen": { "id": 3, "codigo": "PT-MTY", "nombre": "Almacén PT Monterrey", "sucursal": 1 },
  "almacen_destino": { "id": 28, "codigo": "PROC-BORD", "nombre": "Estación de Bordado (PROCESO)", "sucursal": 1 },
  "header": {
    "fecha_picking_sugerida": "2026-08-20T09:15:00.123456Z",
    "folio_sugerido_preview": "PICK-000021",
    "tracker": {
      "pct_asignado_pedido": "30.0000",
      "pct_surtido_pedido":   "12.5000",
      "total_prendas_pedido": "80",
      "total_asignado":       "24",
      "total_surtido":        "10"
    }
  },
  "pedido": {
    "id": 125,
    "folio": "PD-000125",
    "cliente": 15,
    "cliente_nombre": "Cliente Demo",
    "sucursal": 1,
    "sucursal_nombre": "Matriz",
    "programaciones": [
      { "destino": "APARTADO", "cantidad": 4, "comentarios": "", "almacen_sugerido": { "id": 10, "nombre": "APARTADOS" } },
      { "destino": "BORDADO", "cantidad": 2, "comentarios": "Logo pecho", "almacen_sugerido": null }
    ]
  },
  "picking_detalle": [ ... ]
}
```

`pedido` tiene la misma forma que cada elemento de `pedidos` y solo viene con `?pedido=` (sin él, `null`). En el ejemplo `BORDADO` llega en `null` porque el catálogo no tiene un almacén llamado `BORDADOS` (la "Estación de Bordado" no coincide por nombre).

**Nuevos campos — selectores de almacén (v2)**

| Campo               | Shape (cada item)                                                               | Cuándo usarlo en el UI                                                                                                                                                       |
| ------------------- | ------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `almacenes_origen`  | `{id, codigo, nombre, sucursal, tipo_almacen, permite_salida, permite_entrada}` | Úsalo como **datasource del selector ORIGEN**. Trae los de `permite_salida=True`; si ninguno lo tiene, el catálogo completo (ver _Fallback seguro_). No filtra `estatus`.     |
| `almacenes_destino` | `{id, codigo, nombre, sucursal, tipo_almacen, permite_salida, permite_entrada}` | Úsalo como **datasource del selector DESTINO**. Trae los de `permite_entrada=True`; si ninguno lo tiene, el catálogo completo (ver _Fallback seguro_). No filtra `estatus`. El usuario cambia libremente la sugerencia default de APARTADOS por cualquier otra estación. |
| `almacenes`         | Catálogo completo (sin filtros). Backward-compat.                               | Úsalo solo si el UI requiere vista completa del catálogo. Para los selectores de origen/destino prefiere los dos de arriba.                                                  |

> **Topes (EC-987)**: `operadores`, `almacenes_origen` y `almacenes_destino` traen hasta 100 filas, y cada lista tiene su bandera: `operadores_truncado`, `almacenes_origen_truncado` y `almacenes_destino_truncado` son `true` si quedaron filas fuera. Origen y destino filtran su flag **antes** del tope. `almacenes_truncado` es `true` si hay más de 100 almacenes. `almacenes` trae los primeros 100 por código y, al final, los de origen y destino que no estén entre ellos (por eso puede pasar de 100): todo almacén elegible está en `almacenes`.

> **Fallback seguro**: Si el catálogo de almacenes **no tiene bien prendidos los flags** `permite_salida` / `permite_entrada` (ej: data vieja sin configurar), ambos subsets `almacenes_origen` / `almacenes_destino` **degeneran al catálogo completo** para no bloquear al operador. El admin debe prender estos flags en el catálogo `Almacen` para obtener el filtro óptimo.

**`header.tracker` — KPIs del pedido (v2)**

Siempre presente (shape igual cuando no hay pedido seleccionado: zeros en strings de Decimal). Los porcentajes se calculan como `100 * valor / total_prendas_pedido`.

| Campo                  | Tipo  | Fuente / fórmula                                                             | UI sugerida                 |
| ---------------------- | ----- | ---------------------------------------------------------------------------- | --------------------------- |
| `total_prendas_pedido` | `str` | `SUM(PedidoDetalleTalla.cantidad)` de todo el pedido.                        | Card: "Prendas del pedido"  |
| `total_asignado`       | `str` | `SUM(PickingDetalle.cantidad_asignada)` en pickings activos (no cancelados). | Card: "Asignado a pickings" |
| `total_surtido`        | `str` | `SUM(PickingDetalle.cantidad_surtida)` en pickings activos.                  | Card: "Surtido"             |
| `pct_asignado_pedido`  | `str` | `100 * total_asignado / total_prendas_pedido` (4 decimales fijos).           | Progress bar: "% Asignado"  |
| `pct_surtido_pedido`   | `str` | `100 * total_surtido / total_prendas_pedido` (4 decimales fijos).            | Progress bar: "% Surtido"   |

**`picking_detalle[].sku_base` (EC-1093)**: SKU de modelo/color sin talla de la **variante que se surte** en el renglón (`producto_variante`), no del color del renglón del pedido: siempre concuerda con `producto_variante_sku` y `color_nombre` de la misma fila (`catalogo.codigos.sku_base_variante`). Catálogo interno: `codigo` del producto de la variante + `codigo` del color de la variante, sin espacios y en mayúsculas (`6003703`). Catálogo oficial de Proscai (producto sin `codigo`): `cod_proscai` + los 3 caracteres de color del SKU de la propia variante (`B00066ARE2XC` → `B00066ARE`). `null` en muestras, en tallas sin variante, si el producto tiene `codigo` y el color no, o si el SKU oficial no empieza con `cod_proscai` o no trae talla. Sin consultas extra. Difiere a propósito de `sku_base` en `GET /ventas/pedidos/{id}/`, que es por renglón del pedido (su color y los SKU de todas sus tallas).

**Notas sobre existencia y picking parcial**

- `existencia_fisica`: lo que físicamente hay en el almacén origen (suma de **todas las ubicaciones** del mismo producto/variante).
- `existencia_reservada`: lo que ya está bloqueado por **reservas `ACTIVA`** de **cualquier otro picking/documento** (misma empresa/sucursal, mismo almacén). No incluye reservas `APLICADA` porque una reserva aplicada ya habría sido consumida en su movimiento físico correspondiente. No se limita a las tallas del pedido actual: todos los pedidos que compiten por la misma clave de stock suman.
- `existencia_disponible` = `existencia_fisica` - `existencia_reservada`.
- `maximo_picking_permitido` = `min(cantidad_pendiente, existencia_disponible)`.
  - Ejemplo: si el pedido pide 50 pz y solo hay 30 disponibles, el máximo que podrá enviarse en `cantidad_asignada` es 30 (picking parcial).
- **Validación agregada por clave de stock**: cuando varias líneas/tallas del pedido tienen `variante = null` y comparten el mismo `producto`, todas consumen la misma clave `(producto_id, None)`. El backend suma todas las `cantidad_asignada` de esa clave y valida el conjunto contra la existencia agregada (no solo línea por línea). El frontend puede asumir que cada línea individual cumple, pero el total de líneas con la misma clave no excederá el stock real.

**Notas sobre `header.folio_sugerido_preview`**

- El preview usa la misma lógica de formato que `SerieFolio.get_siguiente_folio()` (incluye `serie`, `relleno_ceros`, `separador`, `incluir_anio` y reinicios anuales), por lo que coincide con el folio real asignado en el POST.
- **No es vinculante**: es solo una sugerencia pre-visualización. Dos usuarios que hagan el GET onboarding simultáneamente verán el mismo preview; el consecutivo real y definitivo se reserva de forma transaccional dentro del `POST` de creación del picking.

**Indicadores de órdenes de trabajo**

Por cada línea/talla se exponen tres booleanos + su JSON config:

| Campo                  | Significado                           | UI sugerida                             |
| ---------------------- | ------------------------------------- | --------------------------------------- |
| `requiere_bordado`     | La prenda del pedido incluye bordado. | Mostrar indicador visual (badge/ícono). |
| `requiere_reflejante`  | La prenda incluye reflejante.         | Mostrar indicador visual.               |
| `requiere_corte_manga` | La prenda requiere corte de manga.    | Mostrar indicador visual.               |
| `servicios`            | Lista de los servicios que lleva: `BORDADO`, `REFLEJANTE`, `CORTE_MANGA` (vacía si ninguno). | Etiquetas en la tabla. |

**Surtido por servicio (`programacion_destino`)**

- `GET onboarding/?pedido=…&programacion_destino=BORDADO|REFLEJANTE|CORTE_MANGA`: `picking_detalle` trae sólo las tallas que llevan ese servicio. Una talla con varios servicios aparece en cada uno. `EMBARQUE`, `APARTADO` o sin el parámetro: todas, como antes. Otro valor: `400 {"programacion_destino"}`.
- `POST /wms/pickings/` (y `onboarding/`) con `programacion_destino` BORDADO/REFLEJANTE/CORTE_MANGA: una talla que no lleva ese servicio → `400 {"picking_detalle"}` y no se crea nada.

> Las órdenes de trabajo **no se generan automáticamente** en el POST de creación del picking. Si la prenda requiere bordado/reflejante/corte, se genera su orden correspondiente usando **los endpoints del módulo Producción** (ej: `POST /api/v1/produccion/orden-bordado/onboarding/`).

---

### 2) Crear Picking desde Onboarding

- **Endpoint**: `POST /api/v1/wms/pickings/onboarding/` (o `POST /api/v1/wms/pickings/`)
- **Permiso (EC-987)**: `C-WMS-PICKING` en las dos rutas, con la misma regla y el mismo `403` que el onboarding; se revisa antes que el body.
- **Objetivo (rediseño v2: _Tracker de prendas_)**: crea `Picking` + `PickingDetalle` con su folio y una **transferencia (folio TR)** que mueve las prendas de `almacén origen → almacén destino` (`Existencia` + `MovimientoInventario`), timbrada con la empresa/sucursal del pedido. No crea reservas ni órdenes de producción.

**Qué hace el POST (3 pasos)**

1. Next.js envía encabezado + `picking_detalle` con las cantidades reales a surtir por línea/talla, y el `almacen_destino` seleccionado por el operador (libre, desde `almacenes_destino`).
2. El backend valida (**errores campo-específicos `{"almacen_destino": "..."}` para poder bindear al form en Next.js**):
   - `cantidad_asignada` ≤ `cantidad_pendiente` de la talla.
   - `cantidad_asignada` ≤ `existencia_disponible` en el almacén origen (comparación contra existencia agregada por clave de stock).
   - **Validación agregada por clave**: la suma de `cantidad_asignada` de todas las líneas que comparten la misma clave `(producto_id, variante_id)` (incluyendo `variante_id = null`) debe ser ≤ la existencia disponible agregada de esa clave. Previene que múltiples tallas de un mismo producto sin variante agoten colectivamente el stock.
   - **Validación de almacenes (nuevas en v2)**:
     - `almacen.permite_salida = True` → 400 `{"almacen": "..."}` si no cumple.
     - `almacen_destino.permite_entrada = True` → 400 `{"almacen_destino": "..."}` si no cumple.
     - `almacen != almacen_destino` → 400 `{"almacen", "almacen_destino"}` (ambos campos) si son el mismo.
     - Cross-tenant: ambos almacenes deben pertenecer a la misma `empresa` y `sucursal` permitidas del usuario.
3. Genera el folio único, crea la transferencia (folio TR) que mueve `Existencia` del almacén origen al destino (con su `MovimientoInventario`), crea el documento `Picking` + `PickingDetalle` (bulk_create) y responde el picking.

> El **movimiento de inventario** sí ocurre en este endpoint, vía la transferencia TR del paso 3; no se crean reservas. Las órdenes de producción quedan **fuera**: se generan desde el módulo Producción.
>
> Crear el picking es surtir: cada línea nace con `cantidad_surtida = cantidad_asignada` y estado `SURTIDA`. Si una línea pasa a `PARCIAL` o `FALTANTE`, lo no surtido se libera: `cantidad_asignada` baja a `cantidad_surtida` (en `save()` y con un CHECK en la base, #1482), así el pedido vuelve a "Por surtir" en vez de salir de las dos pestañas de Pedidos WMS. El picking queda `Completado` si cada línea cubre todo lo pendiente de su talla; si no, `Parcial`. Desde ese momento suben `total_asignado`, `total_surtido` y sus porcentajes en `header.tracker`, `cantidad_surtida_picking` por talla y `piezas_surtidas` del listado de pedidos. Empacar ya no cambia `cantidad_surtida`: solo registra lo empacado, con lo surtido como tope.

**Body**

```json
{
  "pedido": 125,
  "operador": 8,
  "almacen": 3,
  "almacen_destino": 28,
  "prioridad": "MEDIA",
  "tipo": "ORDER_PICKING",
  "observaciones": "Surtido parcial 30 pz, envío directo a estación de bordado (alm. 28)",
  "picking_detalle": [
    {
      "pedido_detalle_talla": 990,
      "cantidad_asignada": "30.0000",
      "observaciones": "Bordado especial — ya abierto OB en Produccion"
    },
    {
      "pedido_detalle_talla": 991,
      "cantidad_asignada": "2.0000"
    }
  ]
}
```

**Campos requeridos**

- `pedido`
- `operador`
- `almacen` (almacén origen)
- `picking_detalle` (cada línea con `pedido_detalle_talla` y `cantidad_asignada > 0`)
- **`almacen_destino`**: en la práctica **el UI debe enviarlo** (proviene del selector `almacenes_destino`). Si no se envía, el backend intenta una sugerencia por conveniencia (ver abajo).

**Campos opcionales / low-noise**

- `almacen_destino`: si se **omite** del body, el backend lo resuelve en este orden:
  1. Busca el almacén `APARTADOS` (nombre iexact) de la misma empresa + sucursal del pedido.
  2. Si `APARTADOS` no existe, devuelve **HTTP 400** `{"almacen_destino": "Selecciona un almacén destino. No existe un APARTADOS default configurado para Sucursal X."}` — pide al usuario que elija uno del selector.
- `prioridad`: `BAJA`, `MEDIA`, `ALTA`
- `tipo`: `ORDER_PICKING`, `BATCH_PICKING`, `WAVE_PICKING`, `ZONE_PICKING`
- `oleada`, `zona_almacen`, `lote`
- `fecha_inicio`, `fecha_fin`, `fecha_limite`
- `observaciones`
- Por cada línea en `picking_detalle`:
  - `generar_orden_bordado` / `generar_orden_reflejante` / `generar_orden_corte_manga`: **aceptados pero IGNORADOS en el v2 de create**. Las órdenes de trabajo se generan desde Produccion endpoints dedicados. No se rechazan para mantener bajo ruido con Next.js.
  - `observaciones`

**Validaciones principales (resumen)**

- El pedido debe pertenecer a la empresa del usuario.
- El almacén origen y destino deben pertenecer a la misma empresa y sucursal del pedido.
- El almacén origen **debe tener** `permite_salida=True`.
- El almacén destino **debe tener** `permite_entrada=True`.
- El almacén origen y destino **no** pueden ser el mismo (400 campo-específico en `almacen` + `almacen_destino`).
- El operador debe estar activo y pertenecer a la misma empresa.
- Cada renglón debe incluir `pedido_detalle_talla` y `cantidad_asignada > 0`.
- Cada cantidad enviada **no** puede exceder lo pendiente del pedido para esa talla.
- Cada cantidad enviada **no** puede exceder la `existencia_disponible` en el almacén origen.
- El avance del surtido no se guarda en `Pedido`; se calcula desde `PickingDetalle` (lo expone `header.tracker` en el GET onboarding).

**Respuesta**

```json
{
  "id": 14,
  "folio": "PICK-000014",
  "pedido": 125,
  "pedido_folio": "PD-000125",
  "operador": 8,
  "operador_nombre": "Juan Perez",
  "almacen": 3,
  "almacen_nombre": "Almacén PT Monterrey",
  "almacen_destino": 28,
  "almacen_destino_nombre": "Estación de Bordado (PROCESO)",
  "prioridad": "MEDIA",
  "tipo": "ORDER_PICKING",
  "estado": "Pendiente",
  "total_lineas": 2,
  "total_lineas_completas": 0,
  "observaciones": "Surtido parcial 30 pz",
  "ordenes_trabajo_generadas": [],
  "picking_detalle": [
    {
      "id": 51,
      "pedido_detalle": 301,
      "pedido_detalle_talla": 990,
      "producto": 22,
      "producto_nombre": "Playera Dry Fit",
      "producto_variante": 91,
      "producto_variante_nombre": "Playera Dry Fit Negra M",
      "talla_id": 4,
      "talla_nombre": "M",
      "cantidad_solicitada": "30.0000",
      "cantidad_asignada": "30.0000",
      "cantidad_surtida": "0.0000",
      "estado": "PENDIENTE",
      "operador": 8,
      "operador_nombre": "Juan Perez",
      "ubicacion": null,
      "ubicacion_nombre": null,
      "lote": null,
      "fecha_surtido": null,
      "diferencia": "0.0000",
      "motivo_diferencia": null,
      "observaciones": "Bordado especial"
    }
  ]
}
```

**Notas para Next.js (v2 rediseño)**

- Sí es necesario enviar `picking_detalle` en el onboarding `POST`.
- El frontend decide qué tallas y cantidades se surtirán en ese picking; debe **respetar** `maximo_picking_permitido` reportado por el GET onboarding (el backend lo validará de nuevo).
- **Usa los selectores nuevos**: `almacenes_origen` para el selector de origen, `almacenes_destino` para el de destino. El usuario puede elegir **cualquier almacén válido** como destino, no solo `APARTADOS`.
- Maneja el 400 **campo-específico**: la mayoría de errores de almacén vienen como `{"almacen_destino": "..."}` o `{"almacen": "..."}` — muestralos sobre el selector correcto.
- Los checkbox `generar_orden_*` pueden mandarse pero se ignoran en el POST de picking; la generación de OT se hace desde endpoints Produccion (ver sección `Orden de Bordado Onboarding`).
- El `Pedido` es solo referencia comercial; el avance real se consulta desde:
  - `GET onboarding` **`header.tracker`** (KPI compacto para encabezado del form).
  - Historial de `PickingDetalle` si se requiere vista granular.
- Si frontend necesita mostrar el surtido creado, puede usar la respuesta del `POST` o consultar el `GET` de detalle.
- `ordenes_trabajo_generadas` siempre devuelve `[]` en este endpoint. Las OT se vinculan desde sus endpoints de Producción.

### Trasladar un Picking a otro almacén

- **Endpoint**: `POST /api/v1/wms/pickings/{id}/trasladar/`
- **Body**: `{"almacen": <id>, "observaciones": "opcional"}`
- Mueve el picking y **sus prendas** a otro almacén (p. ej. de Bordados o Apartados a Embarque, para empacarlo). Genera una transferencia (folio TR) del almacén donde están hoy las prendas al nuevo; se puede trasladar varias veces y cada una deja su TR. Dónde están hoy: `almacen_destino` si el picking tiene TR y destino; si no, `almacen`.
- Después: `almacen` = el nuevo, `almacen_destino` = `null`, `transferencia` = la TR del traslado (`null` si el picking no tiene líneas que mover).
- Exige el permiso `C-WMS-PICKING` (`403` sin él). La TR se timbra con la empresa/sucursal del picking, no la del usuario.
- El picking expone ese almacén ya resuelto como `almacen_actual` / `almacen_actual_nombre` (solo lectura) en el listado, el detalle, el alta y esta respuesta.
- Solo estados Pendiente/Asignado/En proceso/Pausado/Parcial/Completado; lo surtido no lo impide y no cambia. El almacén debe ser de la misma empresa y sucursal, activo, permitir entradas y ser distinto al actual. Sin existencia suficiente en el almacén actual → `400` y no se mueve nada. Se limpian las `ubicacion` de línea de otro almacén y se registra en observaciones y en auditoría (`TRASLADO_PICKING`).
- Respuesta `200` con el picking actualizado; `400` si no cumple; `404` si es de otra empresa/sucursal.
- **Reintento seguro (#1850)**: `Idempotency-Key` opcional; misma clave y mismo body → `200` con el surtido, sin otra TR. La misma clave con otro almacén → `400` `idempotency_mismatch` (ver «Compras - Reintentos seguros»).

### 3) Listar Pickings

- **Endpoint**: `GET /api/v1/wms/pickings/`
- **Descripción**: devuelve los pickings visibles para la empresa y sucursales del usuario autenticado.
- **Nota**: cada registro incluye `almacen_destino`, `almacen_destino_nombre`, `almacen_actual`, `almacen_actual_nombre` (dónde están hoy las prendas, ver Trasladar) y el nested `ordenes_trabajo[]` (vacío para pickings creados con el flujo tradicional; con valores cuando OT se vinculan manualmente por PickingOrdenTrabajo desde Producción).
- **Folio (#1245)**: el de picking y el de su TR son únicos por empresa (`uq_picking_empresa_folio`, `uq_transferencia_empresa_folio`). Si otra sucursal de la empresa usa la misma serie, el alta salta los folios ya ocupados en vez de repetir `...-000001`.
- **Contrato del listado (#1284, consolidado en #1288)**: `?vista=lista` es la lista ligera (sin `picking_detalle` ni `ordenes_trabajo`); `GET pickings/resumen/` las tarjetas (`por_empacar`, `surtidos_hoy`, `piezas_por_destino`) y `GET pickings/filtros/` los catálogos de clientes y operadores. Filtros (listado, `resumen/` y `kpis/`): `estado`, `programacion_destino`, `estado_empaque`, `cliente`, `operador`, `fecha_desde`/`fecha_hasta`, `pedido_fecha_entrega_desde`/`_hasta` y `search`; también `prioridad` y `almacen_actual`, que la tabla del ERP no usa pero siguen disponibles para otros clientes. `ordering` acepta la lista de `CAMPOS_ORDEN` (la tabla usa `created_at`, `pedido_fecha_entrega`, `piezas`, `estado_empaque`, con desempate por `id`).
- **Obsoletos (#1288), siguen respondiendo igual**: `?resumen=1` (alias de `vista=lista`; no tiene relación con `resumen/`) y `GET pickings/kpis/` (EC-921: `total`, `lineas_por_surtir`, `por_prioridad`); el OpenAPI los marca `deprecated`. Usa `vista=lista` y `resumen/`.

### 4) Detalle de Picking

- **Endpoint**: `GET /api/v1/wms/pickings/{id}/`
- **Descripción**: devuelve encabezado y `picking_detalle` del surtido. El listado, el alta y `trasladar/` responden la misma forma.
- **Alcance (EC-882)**: la empresa activa (`user.empresa`), superusuario incluido; dentro de ella el superusuario y el admin ven todas las sucursales y el resto `sucursales_permitidas()`. Otra empresa → `404` en el detalle (y en `trasladar/`), `[]` en el listado.
- **Cliente (EC-882)**: `pedido_vinculado: {id, folio, cliente: {id, nombre, razon_social, rfc}}`, la misma forma y regla que en los detalles de OP, OB, OR y OCM (EC-880): el cliente sale en bloque de la foto que guarda el pedido o, sin foto, del cliente vivo. `pedido` y `pedido_folio` no cambian.
- **Renglones (EC-882)**: `sku`, `color_id`/`color_nombre` y `talla_id`/`talla_nombre` salen siempre de la misma variante, la surtida en la línea: su `producto_variante` (catálogo) o, si no tiene, su `variante_produccion` (muestra, con su propio SKU, color y talla). Nunca de la variante que hoy tenga la talla del pedido: editar el pedido después del picking no cambia el renglón. Si esa variante no trae talla, `talla_*` va en `null`. Sólo cuando la línea no tiene ninguna de las dos variantes, `talla_*` sale de la talla del pedido (`pedido_detalle_talla.talla`) y `sku`/`color_*` van en `null`. `sku_muestra` es siempre el SKU de la muestra: en una línea de muestra es igual a `sku`; si la línea tiene las dos variantes, `sku` es el de catálogo (lo surtido) y `sku_muestra` el de la muestra, y pueden diferir. `producto_nombre` es el nombre del producto o, sin producto, el de la muestra; en una línea de muestra `producto`, `producto_variante` y `producto_variante_nombre` vienen en `null`.
- **Nota**: incluye `almacen_destino`, `almacen_destino_nombre` y expone el nested **`ordenes_trabajo[]`** (read-only, `related_name="ordenes_trabajo"` del modelo `PickingOrdenTrabajo`). Cada renglón contiene:
  - `tipo_orden`: `BORDADO` | `REFLEJANTE` | `CORTE_MANGA` (enum).
  - `tipo_orden_label`: label humano del tipo (ej: `"Bordado"`).
  - `orden_bordado` / `orden_reflejante` / `orden_corte_manga`: FK id al módulo de producción correspondiente (dos serán `null`, uno tendrá valor).
  - `orden_bordado_folio` / `orden_reflejante_folio` / `orden_corte_manga_folio`: folio formateado de la OT asociada (o `null`).

---

## 📦 WMS - Avance de surtido por pedido (`surtido-pedidos`)

Vista informativa de solo lectura de lo que cada pedido lleva en WMS (#1223, #1255). La usan Avance de surtido y las pestañas "Por surtir" y "Surtidos" de Pedidos WMS (EC-988). Reglas completas en el docstring de `wms/api/surtido.py`.

- **Surtidas**: Σ `cantidad_surtida` de pickings y renglones no cancelados, sólo renglones con talla del pedido. Lo asignado cuenta como surtido desde que se crea el picking.
- **Comprometidas**: Σ por talla de `max(pedida − surtida, 0)`: una talla sobre-surtida no compensa a otra.
- **Empacadas** y **despachadas**: informativas. **Salidas manuales**: neto de salidas menos entradas ligadas al pedido fuera de WMS; no cuentan como surtido.
- **Etapa**: `DESPACHADO` (lo despachado cubre cada talla), `SURTIDO` (lo surtido cubre cada talla), `PARCIAL` (algo surtido) o `SIN_SURTIR`.
- **Surtido completo**: `pedidas > 0` y `comprometidas = 0`.
- **Alcance**: pedidos `activo` de la empresa activa (`user.empresa`), superusuario incluido; dentro de ella el superusuario y el admin ven todas las sucursales y el resto `sucursales_permitidas()`. Sin empresa → `200` vacío para el superusuario y el admin (el resto recibe el `403` del permiso, abajo). Otra empresa → `404` en el detalle y fuera del listado.
- **Permiso (#1868)**: todas las lecturas (listado, detalle, `filtros/` y `resumen/`, también en `HEAD`) piden `R-WMS-PEDIDOS` (Pedidos de almacén, `/wms/orders`) o `R-WMS-PICKING` (Avance de surtido, `/wms/order-fulfillment`), los códigos de las dos pantallas del front que lo leen (`nucleo.permisos.CODIGOS_WMS_SURTIDO_PEDIDOS`). Superusuario y admin de empresa pasan siempre; sin el código → `403 {"detail": "No tienes permiso para consultar esta información."}`. `R-WMS` (módulo) y `C-WMS-PICKING` (alta de surtido) no bastan. Sin empresa activa no hay códigos (son por empresa) → `403`, salvo un permiso concedido sin empresa (#1038). Antes bastaba la sesión. El alcance no cambia. Para quien no es admin cuesta 1 consulta fija por petición (sus códigos), no por fila.

### 1) Listado

- **Endpoint**: `GET /api/v1/wms/surtido-pedidos/`
- **Paginación**: `?page=&page_size=` (50 por omisión, máximo 200) → `{count, next, previous, results}`.
- **Fila**: `id`, `folio`, `cliente_nombre`, `sucursal_id`, `estatus`, `estatus_display`, `fecha_confirmacion`, `created_at`, `etapa`, `pedidas`, `surtidas`, `comprometidas`, `empacadas`, `despachadas`, `pct_surtido`, `pct_empacado`, `pct_despachado`, `salidas_manuales`. Las cantidades son números; los `pct_*` son porcentajes con 2 decimales, sin tope en 100 (pueden pasar de 100 con sobre-surtido).
- **Conjunto** (también lo usa `filtros/`):

| Parámetro | Efecto |
|---|---|
| `estatus` | Estatus separados por coma o `todos`. Por omisión `3,4` (autorizados y en proceso). Lista inválida → `400`. |
| `por_surtir=1` | Lo que ofrece el onboarding de picking, con la misma expresión (`pedidos_por_surtir_q`): estatus 3 o 4, programado por mesa de control, no retenido y con alguna talla surtible pendiente (línea con producto, o muestra con SKU de muestra activo, con pedida > asignada). Fija el estatus e **ignora `estatus`**. Un pedido cuyo único pendiente son muestras sin SKU no entra. |
| `completo=1` | Surtido completo. La pestaña "Surtidos" usa `estatus=todos&completo=1`. |
| `pendientes=1` | `comprometidas > 0`. |

Las banderas (`por_surtir`, `completo`, `pendientes`) aceptan `1`, `true` o `si`, sin distinguir mayúsculas, como las de `pickings/`.

- **Filtros de columna** (sólo el listado):

| Parámetro | Efecto |
|---|---|
| `q` | Contiene, en el folio o en `cliente_nombre`; con dígitos ASCII (con o sin `#`, con o sin ceros a la izquierda) también el `id` del pedido (#1864). |
| `sucursal` | Id de la sucursal del pedido. No numérico → `400`. |
| `cliente` | Id del cliente del pedido. No numérico → `400`. |
| `destino` | `APARTADO`, `BORDADO`, `CORTE_MANGA`, `REFLEJANTE` o `EMBARQUE`, uno o varios separados por coma: pasa si **alguna** programación va a ese destino. Fuera de catálogo → `400`. |
| `etapa` | `SIN_SURTIR`, `PARCIAL`, `SURTIDO` o `DESPACHADO`, una o varias separadas por coma, con la misma regla que la `etapa` de la fila. Fuera de catálogo → `400`. |
| `ordering` | `id`, `folio`, `cliente_nombre`, `created_at`, `fecha_confirmacion`, `sucursal__nombre`, las cifras `pedidas`, `surtidas`, `comprometidas`, `empacadas`, `despachadas` y los porcentajes `pct_surtido`, `pct_empacado`, `pct_despachado` (#1486, en las dos pestañas; los `pct_*` se calculan en SQL igual que en la fila: 2 decimales, `0` sin nada pedido), `-` para descendente; desempate por `id` y los vacíos al final. Sin él (o con un campo fuera de la lista), `-id`. Ordenar por una cifra calcula sus subconsultas en todo el conjunto filtrado: con 3000 pedidos, ~150–200 ms por página contra ~25 ms por una columna; mismas consultas. |

- **Con `por_surtir=1`**, cada fila trae además `sucursal_nombre` y `programaciones: [{destino, cantidad, comentarios, almacen_sugerido, surtido, pendiente}]`, la misma forma que `pedidos[]` del onboarding de picking.
- **Consultas**: 2 por petición (`count` + página) sin importar el tamaño de página; 4 con `por_surtir=1` (almacenes sugeridos y surtido por programación de la página, en bloque).

```http
GET /api/v1/wms/surtido-pedidos/?por_surtir=1&destino=BORDADO&ordering=folio&page_size=50
GET /api/v1/wms/surtido-pedidos/?estatus=todos&completo=1&etapa=DESPACHADO
```

### 2) Catálogos de filtros

- **Endpoint**: `GET /api/v1/wms/surtido-pedidos/filtros/`
- Clientes y sucursales con al menos un pedido en el conjunto (`estatus`, `por_surtir`, `completo`, `pendientes`); los filtros de columna se ignoran. Ordenados por nombre. 2 consultas.
- El nombre del cliente es la foto `cliente_nombre` de su pedido más reciente del conjunto (la que muestran las filas y busca `q`), no el nombre vivo del cliente: una opción por cliente.

```json
{"clientes": [{"id": 12, "nombre": "Cliente SA"}], "sucursales": [{"id": 1, "nombre": "Matriz"}]}
```

### 3) Resumen (números de las pestañas)

- **Endpoint**: `GET /api/v1/wms/surtido-pedidos/resumen/`
- Sobre todo lo visible; `q`, los filtros y la paginación se ignoran. 1 consulta.
- `por_surtir` = `count` de `?por_surtir=1`; `surtidos` = `count` de `?estatus=todos&completo=1`.

```json
{"generado_en": "2026-11-27T16:08:00Z", "por_surtir": 28, "surtidos": 13}
```

### 4) Detalle

- **Endpoint**: `GET /api/v1/wms/surtido-pedidos/{pedido_id}/`
- La fila del listado más `renglones`: uno por talla con `pedido_detalle_talla_id`, `pedido_detalle_id`, `producto_id`, `producto_nombre` (o el nombre capturado de la muestra), `producto_nombre_externo`, `sku`, `talla`, `color`, `etapa` y las mismas cifras, por línea del pedido y, dentro de cada una, tallas de chica a grande (orden canónico, #1828). Los parámetros del listado no aplican.

---

## 📦 WMS - Packing

### Estado del embarque (packing) según el envío

- **Al crear el packing:** `PENDIENTE`.
- **Al registrar un envío** (`POST /wms/despachos/`):
  - `ENVIADO_PARCIAL` si quedan renglones vivos sin enviar.
  - `ENVIADO` si ya salieron todos.
- **Al cancelar un envío:** el estado se recalcula con lo que siga en despachos activos; si ya no queda nada enviado, vuelve a `PENDIENTE`.
- **Packing cancelado:** no cambia.
- **Embarques existentes:** la migración `wms 0042` los recalcula con la misma regla.
- **Almacén de embarque (2026-12-11):** solo se empaca lo que está en el almacén `EMBARQUE` (por nombre, sin distinguir mayúsculas, en la sucursal del picking), y el envío saca las prendas de ahí. `APARTADOS` queda para lo apartado al cliente: para embarcarlo se traslada a `EMBARQUE` con `POST /wms/pickings/{id}/trasladar/`, igual que lo que sale de bordados. Los packings creados antes en `APARTADOS` se envían desde ahí: el envío saca las prendas de donde esté el picking.
- **`GET /wms/packings/?vista=lista`:** cada fila trae `despachos: [{id, guia, guias: [{caja, caja_numero, guia}]}]` con los envíos activos, ordenados por id (`[]` si no hay). Va en la misma consulta. El despacho no tiene folio propio, así que se identifica por `id`.

### 1) Onboarding de Packing

- **Endpoint**: `GET /api/v1/wms/packings/onboarding/`
- **Permiso (EC-986)**: `C-WMS-PACKING`, el código de "Nuevo embarque" en el frontend. Superusuario y admin de empresa pasan siempre; sin el código → `403 {"detail": "No tienes permiso para esta acción (C-WMS-PACKING)."}`. `R-WMS-PACKING` no basta.
- **Objetivo**: dar a frontend los `pickings` disponibles para empacar y, al seleccionar uno, devolver exactamente qué líneas siguen pendientes.

**Flujo**

- Si se consulta sin `picking`, regresa el catálogo base de `pickings` visibles para el usuario.
- Si se envía `picking` o `picking_id`, además regresa:
  - encabezado del `picking`
  - líneas `packing_detalle` candidatas
  - cantidad ya empacada históricamente
  - cantidad pendiente por empacar por cada `picking_detalle`
- Con `picking` y `vista=detalle` (EC-987), la respuesta trae solo `picking` y `packing_detalle`, sin la lista `pickings`. Sin `picking`, o con otro valor de `vista`, no cambia nada.
- Un id no numérico o `<= 0` es `400 {"picking": ["Debe ser un id numérico mayor a 0."]}` (EC-987). Un picking que ya no es candidato es `400 {"picking": ["Picking no encontrado o sin acceso."]}`.
- `pickings` trae hasta 50. Para buscar entre todos, usa `pickings/selector/` (abajo).
- `cliente_nombre` (en `pickings`, en `picking` y en `pickings/selector/`) es el nombre congelado en el pedido del picking y, sólo si está vacío o en blanco, el del catálogo (#1870; antes, siempre el del catálogo). Mismas consultas.
- **Qué se ofrece**: pickings no cancelados, en EMBARQUE, con el pedido sin retener y lo empacado por debajo de lo surtido (totales del picking, sin contar nada cancelado). También salen los que no tienen renglones vivos o tienen surtido 0, y los de pedidos cancelados, aunque el alta los rechaza (#1538).

**Ejemplo**

- `GET /api/v1/wms/packings/onboarding/?picking_id=14`

**Respuesta resumida**

```json
{
  "pickings": [
    {
      "id": 14,
      "folio": "PICK-000014",
      "pedido": 125,
      "pedido_folio": "PD-000125",
      "cliente_nombre": "Cliente Demo",
      "sucursal": 1,
      "sucursal_nombre": "Matriz",
      "operador": 8,
      "operador_nombre": "Juan Perez",
      "almacen": 3,
      "almacen_nombre": "Almacén PT Monterrey",
      "estado": "Pendiente"
    }
  ],
  "picking": {
    "id": 14,
    "folio": "PICK-000014",
    "pedido": 125,
    "pedido_folio": "PD-000125",
    "cliente": 15,
    "cliente_nombre": "Cliente Demo",
    "sucursal": 1,
    "sucursal_nombre": "Matriz",
    "operador": 8,
    "operador_nombre": "Juan Perez",
    "almacen": 3,
    "almacen_nombre": "Almacén PT Monterrey",
    "estado": "Pendiente"
  },
  "packing_detalle": [
    {
      "picking_detalle": 51,
      "pedido_detalle": 301,
      "pedido_detalle_talla": 990,
      "producto": 22,
      "producto_nombre": "Playera Dry Fit",
      "producto_variante": 91,
      "producto_variante_nombre": "Playera Dry Fit Negra M",
      "talla": 4,
      "talla_nombre": "M",
      "color": 2,
      "color_nombre": "Negro",
      "ubicacion": null,
      "ubicacion_nombre": null,
      "cantidad_solicitada": "4.0000",
      "cantidad_asignada": "4.0000",
      "cantidad_surtida": "0.0000",
      "cantidad_ya_empacada": "1.0000",
      "cantidad_pendiente_empacar": "3.0000",
      "estado": "PENDIENTE"
    }
  ]
}
```

### 1.1) Selector de pickings por empacar (EC-987)

- **Endpoint**: `GET /api/v1/wms/pickings/selector/`
- **Permiso**: `C-WMS-PACKING`, el del alta de packing; sin el código → `403`.
- **Qué trae**: los mismos candidatos que `packings/onboarding/`, con su alcance, exclusiones y fila, pero sin el tope de 50. Los dos usan la misma función (`PackingService.pickings_candidatos`). El más reciente primero; en empate, el de mayor `id`.
- **Contrato de los selectores de catálogo (EC-886)**: siempre responde `{count, next, previous, results}`. `limit` es 50 por omisión y 500 como máximo; `limit`, `offset` o `ids` inválidos → `400`.
- `q`: contiene, sin distinguir mayúsculas, en el folio del picking, el folio del pedido, el cliente (el nombre guardado en el pedido, el que muestra la fila, o el del catálogo, #1926), el almacén o el almacén actual. Un byte nulo es `400 {"q": ["No se permiten caracteres nulos."]}`.
- `ids=1,2,3` (máx. 500): solo esos, sin aplicar `q`. A diferencia de EC-886, **no salta las exclusiones**: si un documento ya no es candidato, no sale. Sin `limit`, todos caben en una página.
- 2 consultas, más la de permisos si no eres superusuario ni admin.

### 2) Crear Packing desde Onboarding

- **Endpoint**: `POST /api/v1/wms/packings/onboarding/` (o `POST /api/v1/wms/packings/`)
- **Permiso (EC-986)**: `C-WMS-PACKING`, con la misma regla y el mismo `403` que el onboarding; se revisa antes que el body.
- **Objetivo**: registrar el empaque real de una o más líneas de un `picking`, validando contra el pendiente histórico para evitar sobre-empaque.

**Flujo actual**

- Next.js consulta primero el onboarding `GET`.
- El usuario selecciona un `picking` y decide cuánto empacar por cada `picking_detalle`.
- El backend valida:
  - empresa y sucursal del `picking`
  - acceso del usuario a la sucursal
  - que cada `picking_detalle` pertenezca al `picking`
  - que la suma enviada no exceda la cantidad pendiente por empacar
  - que las prendas del picking estén en el almacén `EMBARQUE` (`almacen_actual`); si no, `400 {"picking": "El picking PICK-000044 está en APARTADOS; trasládalo a EMBARQUE para empacarlo."}`
- Si todo es válido, el backend genera el `packing` con su `folio` y crea sus renglones `packing_detalle`.

**Body**

```json
{
  "picking": 14,
  "numero_cajas": 2,
  "peso_total": "12.500",
  "volumen_total": "0.850",
  "observaciones": "Empaque parcial para salida urgente",
  "packing_detalle": [
    {
      "picking_detalle": 51,
      "cantidad_empacada": "3.0000"
    },
    {
      "picking_detalle": 52,
      "cantidad_empacada": "2.0000",
      "observaciones": "Caja separada"
    }
  ]
}
```

**Campos requeridos**

- `picking`
- `packing_detalle`

**Campos opcionales**

- `numero_cajas`
- `peso_total` (kg)
- `volumen_total` (**m³**, hasta 6 decimales; #1499)
- `fecha_inicio`
- `fecha_fin`
- `observaciones`

**Validaciones principales**

- El `picking` debe pertenecer a la empresa del usuario.
- El usuario debe tener acceso a la sucursal del `picking`.
- No se puede empacar un `picking` cancelado.
- Cada línea debe incluir `picking_detalle` y `cantidad_empacada > 0`.
- **Piezas enteras (#1814, #1830)**: `cantidad_empacada` (y `cajas[].contenido[].cantidad`) va entera (`3`, `"3.0000"`). La única fracción que pasa es la de una línea con pendiente de empacar fraccionario (surtido anterior a #1814; `cantidad_pendiente_empacar` del onboarding, p. ej. `"2.5000"`) cuyos renglones suman exactamente ese pendiente: la línea se empaca completa en una sola operación (con cajas, en una o varias, que suman exactamente el pendiente). Si un empaque anterior ya sacó la parte entera, el residuo (`0.5`) es todo el pendiente y se empaca igual. Si no → `400 {"packing_detalle": {"<i>": {"cantidad_empacada": ["Solo se aceptan piezas enteras."]}}}` (con cajas, `{"cajas": {"<c>": {"contenido": {"<i>": {"cantidad": ["Solo se aceptan piezas enteras."]}}}}}`) en cada renglón fraccionario, sin crear nada. Lo empacado así se despacha completo (el despacho manda renglones de packing, sin cantidad propia).
- Cada `picking_detalle` debe pertenecer al `picking` seleccionado.
- La suma enviada por línea no puede exceder la cantidad pendiente histórica.
- El backend contabiliza como histórico todos los `packing_detalle` no cancelados del mismo `picking`.

**Respuesta**

```json
{
  "id": 7,
  "folio": "PAC-000007",
  "pedido": 125,
  "pedido_folio": "PD-000125",
  "picking": 14,
  "picking_folio": "PICK-000014",
  "picking_estado": "Pendiente",
  "picking_almacen": 3,
  "picking_almacen_nombre": "Almacén PT Monterrey",
  "almacen_empaque": 28,
  "almacen_empaque_nombre": "EMBARQUE",
  "operador": 8,
  "operador_nombre": "Juan Perez",
  "usuario": 3,
  "usuario_nombre": "Desarrollo",
  "numero_cajas": 2,
  "peso_total": "12.500",
  "volumen_total": "0.850",
  "observaciones": "Empaque parcial para salida urgente",
  "packing_detalle": [
    {
      "id": 21,
      "packing": 7,
      "picking_detalle": 51,
      "pedido_detalle": 301,
      "pedido_detalle_talla": 990,
      "producto": 22,
      "producto_nombre": "Playera Dry Fit",
      "producto_variante": 91,
      "producto_variante_nombre": "Playera Dry Fit Negra M",
      "talla_id": 4,
      "talla_nombre": "M",
      "cantidad_solicitada": "4.0000",
      "cantidad_asignada": "4.0000",
      "cantidad_surtida": "0.0000",
      "cantidad_empacada": "3.0000",
      "ubicacion": null,
      "ubicacion_nombre": null,
      "caja": null,
      "caja_numero": null,
      "estado": "PENDIENTE",
      "observaciones": null
    }
  ]
}
```

**Notas para Next.js**

- El flujo recomendado es `GET /packings/onboarding/` -> seleccionar `picking` -> `POST /packings/onboarding/`.
- `POST /api/v1/wms/packings/` sigue funcionando, pero para onboarding conviene usar la misma URL `/onboarding/` para mantener el mismo patrón mental que `picking`.
- El frontend no necesita recalcular cantidades históricas; el backend devuelve `cantidad_ya_empacada` y `cantidad_pendiente_empacar`.
- Si un usuario tiene acceso a varias sucursales, el backend valida contra sus sucursales permitidas, no solo contra `sucursal_default`.

### 2.1) Packing por cajas

`POST /api/v1/wms/packings/` (y `/packings/onboarding/`) acepta `cajas` en lugar de `packing_detalle`:

```json
{"picking": 12, "observaciones": "", "cajas": [
  {"numero": 1, "peso": "12.500", "largo": "40", "ancho": "30", "alto": "20",
   "contenido": [{"picking_detalle": 81, "cantidad": "6"}, {"picking_detalle": 82, "cantidad": "5"}]},
  {"numero": 2, "peso": "8.000", "contenido": [{"picking_detalle": 81, "cantidad": "4"}]}
]}
```

- El backend crea las cajas (`PackingCaja`) y un renglón de `packing_detalle` por cada `contenido`, con su `caja`. Calcula `numero_cajas`, `peso_total` (kg, suma de cajas) y `volumen_total` (**m³**: suma de `largo×ancho×alto` de las cajas con medidas, en cm³, entre 1 000 000, con 6 decimales; #1499); lo que mande el cliente en esos campos se ignora. El `volumen` de cada caja sigue en cm³.
- `largo`/`ancho`/`alto` (cm) son opcionales; `volumen` queda `null` si falta alguna.
- 400 con mensaje en `cajas`: por cada `picking_detalle` enviado, la suma en todas las cajas debe ser **igual** a lo surtido pendiente de empacar (con un pendiente fraccionario, ese pendiente exacto: ver piezas enteras arriba); cada caja con al menos una pieza (`contenido` no vacío) y `peso > 0`; números consecutivos desde 1 sin repetir; no se puede mandar `cajas` y `packing_detalle` a la vez.
- El formato anterior (`packing_detalle` con `cantidad_empacada`, sin cajas) sigue funcionando; esos renglones quedan con `caja`/`caja_numero` en `null`.

Lectura (list, retrieve y respuesta del alta): `cajas = [{id, numero, peso, largo, ancho, alto, volumen, piezas, contenido: [{picking_detalle, sku, producto_nombre, color_nombre, talla_nombre, cantidad}]}]` y `caja_numero` en cada renglón de `packing_detalle`. Costo fijo: 3 consultas en list/retrieve sin importar cajas ni renglones.

`GET /api/v1/wms/packings/{id}/pdf/` → `application/pdf`: lista de empaque agrupada por caja (los renglones sin caja van en "Sin caja") y una página de etiqueta por caja ("Caja 1 de 2", folio, pedido, cliente, peso, piezas). Mismo permiso (EC-986: `R-WMS-PACKING` o `CODIGOS_PEDIDO_NEUTRO`; sin ellos, `403`) y mismo alcance que el detalle (404 fuera de alcance).

### 3) Listar Packings

- **Endpoint**: `GET /api/v1/wms/packings/`
- **Descripción**: devuelve los packings visibles para la empresa y sucursales del usuario autenticado, el más reciente primero (`-created_at`, `-id`).
- **Permiso (EC-986)**: `R-WMS-PACKING`, el código de `/wms/packing` en el frontend (`R-WMS` solo abre el módulo). Superusuario y admin de empresa pasan siempre; sin el código → `403`.
- **Sin parámetros**: arreglo completo, cada fila con la forma del detalle (`packing_detalle` y `cajas` anidados), como siempre.
- **Modo servidor (EC-986, `wms/api/packings_listado.py`; mismo mecanismo que pickings)**, combinables entre sí:
  - `vista=lista`: filas ligeras. Otro valor se ignora.
  - `limit` (máx. 500) y `offset`: responde `{count, next, previous, results}`; `count` cuenta el conjunto filtrado. Sin `limit`, arreglo. `limit` u `offset` inválidos → `400`. **`vista` y `limit` no dependen uno del otro**: `vista=lista` sin `limit` es el arreglo completo de filas ligeras, y `limit` sin `vista` pagina filas completas.
  - `search`: contiene, en el folio del packing, del surtido (`picking_folio`) o del pedido, o en `operador_nombre` (el correo solo cuenta si el operador no tiene nombre). Varias palabras: cada una debe coincidir en algún campo.
  - `ordering`: `id`, `folio`, `picking_folio`, `pedido_folio`, `estado`, `numero_cajas`, `operador_nombre`, `created_at`; `-` para descendente y varios separados por coma. Los nulos van al final en ambas direcciones y el desempate es `id` en la dirección del primer campo (se acepta `-id` explícito). Un campo fuera de la lista se ignora; antes, `ordering=packing_detalle` repetía el packing por cada renglón.
- **Costo**: con `vista=lista`, 1 consulta, o 2 con `limit`; la fila completa sigue en 3 (4 con `limit`). Un usuario que no es superusuario ni admin suma 1, la de sus permisos.

Fila de `vista=lista` (mismos nombres y valores que el detalle, más `piezas`):

```json
{
  "id": 7,
  "folio": "PACK-000007",
  "picking_folio": "PICK-000014",
  "pedido": 120,
  "pedido_folio": "PED-000120",
  "pedido_vinculado": {
    "id": 120,
    "folio": "PED-000120",
    "cliente": {"id": 9, "nombre": "Cliente", "razon_social": "Cliente SA de CV", "rfc": "CLI010101AAA"}
  },
  "estado": "PENDIENTE",
  "numero_cajas": 2,
  "peso_total": "10.125",
  "piezas": 7.5,
  "operador_nombre": "Ana López",
  "created_at": "2026-11-30T08:06:14.744925-06:00"
}
```

- `piezas` (número): Σ `cantidad_empacada` de todos los renglones, también en los packings cancelados. `peso_total` sigue siendo decimal como texto.

### 3.1) KPIs de Embarque (EC-986)

- **Endpoint**: `GET /api/v1/wms/packings/kpis/`
- **Permiso**: `R-WMS-PACKING`.
- **Descripción**: las tarjetas de Embarque sobre **todo lo visible** para el usuario (mismo alcance que el listado), sin los packings `CANCELADO`. No recibe parámetros: `search`, `limit`, `offset`, `ordering` y `vista` se ignoran. Una consulta (más la de permisos).

```json
{
  "generado_en": "2026-11-30T14:06:15.905267Z",
  "total_lineas_empacadas": 7,
  "total_cajas": 6,
  "peso_total": "12.625"
}
```

- `total_lineas_empacadas`: renglones con `cantidad_empacada > 0`, sea cual sea el estado del renglón.
- `total_cajas`: Σ `numero_cajas` del encabezado (no cuenta los registros de caja).
- `peso_total`: Σ `peso_total` del encabezado, decimal como texto (`"0.000"` sin packings).

### 4) Detalle de Packing

- **Endpoint**: `GET /api/v1/wms/packings/{id}/`
- **Descripción**: devuelve encabezado y `packing_detalle` del empaque registrado. El alta y el listado sin `vista=lista` responden la misma forma. Los parámetros del listado no lo afectan.
- **Permiso (EC-986)**: `R-WMS-PACKING` o cualquiera de los códigos de `/orders/[id]` (`CODIGOS_PEDIDO_NEUTRO`, p. ej. `R-CRM-PEDIDOS` o `R-COMPRAS-OC`): el detalle también se abre desde los documentos del pedido. `packings/{id}/pdf/` usa la misma regla.
- **Alcance (EC-882)**: la empresa activa (`user.empresa`), superusuario incluido; dentro de ella el superusuario y el admin ven todas las sucursales y el resto `sucursales_permitidas()`. Otra empresa → `404` en el detalle, `[]` en el listado.
- **Cliente (EC-882)**: `pedido_vinculado: {id, folio, cliente: {id, nombre, razon_social, rfc}}`, la misma forma y regla que en los detalles de OP, OB, OR y OCM (EC-880): el cliente sale en bloque de la foto que guarda el pedido o, sin foto, del cliente vivo. `pedido` y `pedido_folio` no cambian.
- **Renglones (EC-882)**: cada renglón se lee de su `picking_detalle`, con la misma regla que picking: `sku`, `color_id`/`color_nombre` y `talla_id`/`talla_nombre` salen siempre de la misma variante, la surtida en la línea: su `producto_variante` (catálogo) o, si no tiene, su `variante_produccion` (muestra, con su propio SKU, color y talla). Nunca de la variante que hoy tenga la talla del pedido: editar el pedido después del picking no cambia el renglón. Si esa variante no trae talla, `talla_*` va en `null`. Sólo cuando la línea no tiene ninguna de las dos variantes, `talla_*` sale de la talla del pedido (`pedido_detalle_talla.talla`) y `sku`/`color_*` van en `null`. `sku_muestra` es siempre el SKU de la muestra: en una línea de muestra es igual a `sku`; si la línea tiene las dos variantes, `sku` es el de catálogo (lo surtido) y `sku_muestra` el de la muestra, y pueden diferir. `producto_nombre` es el nombre del producto o, sin producto, el de la muestra; en una línea de muestra `producto`, `producto_variante` y `producto_variante_nombre` vienen en `null`. Agrega además `variante_produccion` (id). `talla_id` viaja siempre (antes se omitía si faltaba la talla del pedido).
- **Orden (#1828)**: `packing_detalle` va por caja y línea del pedido (en el orden en que se capturaron) y, dentro, tallas de chica a grande (orden canónico de EC-1080, con la talla del renglón); `cajas[].contenido` y la sección "Sin caja" del PDF, por línea con la misma regla. Solo cambia el orden: mismos renglones y mismas 3 consultas.
- **Almacén de empaque (#1852)**: `almacen_empaque` (id) y `almacen_empaque_nombre`: dónde estaban las prendas al empacar, el almacén actual del picking en el alta (hoy siempre EMBARQUE). Lo fija el alta y no cambia aunque el picking se traslade después (con el packing cancelado). Viene en el detalle, el listado sin `vista`, la respuesta del alta (también la repetida con `Idempotency-Key`) y la de `cancelar/`; `?vista=lista` y `kpis/` no cambian. `null` sólo en packings dados de alta antes de este cambio que ya estaban cancelados o son anteriores al 14-nov-2026 (00:00 de México): para esos no se infiere. `picking_almacen`/`picking_almacen_nombre` no cambian: son el `almacen` del picking (su origen o el último al que se trasladó), no dónde se empacó; para mostrar dónde se empacó, usar `almacen_empaque_nombre`.

---

## 📦 WMS - Transferencias

### Listado de Transferencias (EC-1038)

- **Endpoint**: `GET /api/v1/wms/transferencias/`: sin `limit`, el arreglo de siempre (sin renglones); con `limit` (máx. 500) y `offset`, `{count, next, previous, results}`.
- `vista=lista`: alias de la misma fila ligera. Otro valor → `400`.
- **Filtros** (inválidos → `400`): `status` (varios por coma), `almacen_origen`, `almacen_destino`, `almacen` (cualquiera de los dos lados), `usuario`, `fecha_desde`/`fecha_hasta` sobre `fecha_creacion` (días de México, inclusivos).
- **`search`**: contiene en el folio, el nombre del almacén de origen o destino, el nombre del usuario o las observaciones.
- **`ordering`**: `folio`, `status`, `fecha_creacion`, `usuario_nombre`, `almacen_origen_nombre`, `almacen_destino_nombre`, `id`. Nulos al final, desempate por `id`; por defecto el más reciente primero. Otro campo → `400`.
- **Listado estricto (#1708)**: un parámetro que no admite → `400 {"parametros": ["Parámetros no soportados: page. Soportados: almacen, almacen_destino, almacen_origen, fecha_desde, fecha_hasta, limit, offset, ordering, search, status, usuario, vista."]}`; antes se ignoraba con `200` y la respuesta parecía filtrada. `filtros/` admite y valida el mismo conjunto. `format` siempre pasa; va después del `403` y antes de validar los valores. El detalle, el alta y `revertir/` no cambian.
- **Catálogos**: `GET /api/v1/wms/transferencias/filtros/` con los mismos filtros, sin `search`: `{almacenes: [{id, nombre}], usuarios: [{id, nombre}], estatus: [...]}` presentes. Sin `resumen/`.

### Detalle de Transferencia

- **Endpoint**: `GET /api/v1/wms/transferencias/{id}/` (listado: `GET /api/v1/wms/transferencias/`, sin renglones)
- **Permiso (EC-1038)**: el detalle pide `R-CONFIGURACION`, `R-WMS-PICKING`, alguno de los códigos de `/orders` (`CODIGOS_PEDIDO_NEUTRO`), `R-CORE` o `R-CORE-REPORTES`; el listado y `filtros/`, `R-CONFIGURACION`. Superusuario y admin de empresa pasan siempre; sin el código → `403`.
- **Descripción**: encabezado (`folio`, `status`, `fecha_creacion`, almacenes origen/destino con nombre, `usuario_nombre`, `observaciones`) y `transferencia_detalle`.
- **Alcance (EC-882)**: la empresa activa (`user.empresa`), superusuario incluido; dentro de ella el superusuario y el admin ven todas las sucursales y el resto `sucursales_permitidas()`. Otra empresa → `404` en el detalle, `[]` en el listado.
- **Renglones (EC-882)**: además de `producto`, `producto_variante`, sus nombres, `cantidad`, ubicaciones, `lote` y `serie`, cada renglón trae `variante_produccion`, `sku_muestra`, `sku`, `color_id`, `color_nombre`, `talla_id` y `talla_nombre`, con la misma regla que picking, salvo que la transferencia no tiene talla de pedido: una línea sin variante deja `sku`, `color_*` y `talla_*` en `null`. La transferencia que crea un picking de una talla con SKU de muestra lleva la línea con `variante_produccion` y `producto_nombre` = nombre de la muestra (antes llegaba con producto, variante y nombres en `null`).
- **Permiso del alta (#1821)**: `POST /api/v1/wms/transferencias/` pide `C-CONFIGURACION`, el código de "Nuevo traspaso" en el frontend (Configuración → Traspasos), y lo revisa antes que el body y que la `Idempotency-Key` (un `403` no aparta la clave). Superusuario y admin de empresa pasan siempre; sin el código → `403 {"detail": "No tienes permiso para esta acción (C-CONFIGURACION)."}`. `R-CONFIGURACION` no basta. El código no amplía el alcance (empresa activa y sucursales de los almacenes, como antes); `revertir/` sigue pidiendo `WMS-CANCELAR` o Mesa de Control.
- **Almacenes de otra empresa (#1929)**: en `POST /api/v1/wms/transferencias/`, un `almacen_origen` o `almacen_destino` de otra empresa responde igual que un id que no existe: `400` en la llave del campo (`almacen_origen` o `almacen_destino`) con el mensaje estándar de DRF de un id inexistente, también para superusuario (su empresa activa) y admin de empresa. Antes respondía `400` con "El almacén de origen pertenece a una empresa distinta a la del usuario.", lo que dejaba saber qué ids existen en otras empresas. Los almacenes sin empresa se siguen aceptando como antes (decisión pendiente en #1929). Sin consultas nuevas.
- **Ubicaciones en el alta (#1716)**: `POST /api/v1/wms/transferencias/` aplica a la existencia las ubicaciones de cada renglón. Con `ubicacion_origen`, las piezas salen primero de esa ubicación y, si no alcanza, se completan con las demás filas del almacén (en orden de id); con `ubicacion_destino`, llegan a la fila de esa ubicación (o a una nueva con ella). Sin ubicaciones, igual que antes: salen en orden de id y llegan a la fila más antigua del artículo en el almacén destino. La reversa (`revertir/`) intercambia las ubicaciones y sigue la misma regla. Cada ubicación debe ser de su almacén: si no, `400 {"transferencia_detalle": {"<i>": {"ubicacion_origen": ["La ubicación no pertenece al almacén de origen."]}}}` (o `ubicacion_destino`) y no se mueve nada.
- **Piezas enteras en producto terminado (#1858, #1860)**: en `POST /api/v1/wms/transferencias/`, un renglón cuyo producto es de tipo `PT` va por piezas enteras. El producto es el de la existencia que se mueve: el `producto_base` de la muestra si el renglón trae `variante_produccion` (y ese producto base existe), si no el de su `producto_variante`, si no su `producto`. Enteros: `2` o `"2.0000"`, como en surtido y embarque. Con fracción → `400 {"transferencia_detalle": {"<i>": {"cantidad": ["Solo se aceptan piezas enteras."]}}}`, sólo en esos renglones (junto con los de ubicación, si los hay), y no se mueve nada. Materia prima, otros tipos y productos sin tipo siguen aceptando fracciones (hasta 4 decimales). Las TR que arma el servidor (surtido, `trasladar/`, retorno por cancelación y `revertir/`) no cambian: la reversa de una TR anterior con fracción sigue procediendo. Una consulta más, sólo si algún renglón trae fracción.

---

## 📦 WMS - Despacho

### 1) Onboarding de Despacho

- **Endpoint**: `GET /api/v1/wms/despachos/onboarding/`
- **Permiso (EC-986)**: `C-WMS-ENVIO`, el código de "Nuevo envío" en el frontend. Superusuario y admin de empresa pasan siempre; sin el código → `403 {"detail": "No tienes permiso para esta acción (C-WMS-ENVIO)."}`. `R-WMS-ENVIO` no basta.
- **Objetivo**: dar a frontend los `packings` disponibles para despacho y, al seleccionar uno, devolver los `envios` del mismo pedido y las líneas `packing_detalle` que siguen pendientes por despachar.

**Ligado al modelo**

- `despacho` va ligado a `packing` y opcionalmente a `envio`
- `despacho_detalle` va ligado a `despacho` y `packing_detalle`
- esto sigue exactamente la estructura de [DOCS/arquitectura/dbdiagram.io.md](../arquitectura/dbdiagram.io.md)

**Flujo**

- Si se consulta sin `packing`, regresa el catálogo base de `packings` visibles para el usuario.
- Si se envía `packing` o `packing_id`, además regresa:
  - encabezado del `packing`
  - `envios` del mismo pedido
  - líneas `despacho_detalle` candidatas
  - bandera `ya_despachado`
  - bandera `disponible_para_despacho`
- Con `packing` y `vista=detalle` (EC-987), la respuesta no trae la lista `packings`; `choferes` se queda (siempre viene: `[]` sin empresa). Sin `packing`, o con otro valor de `vista`, no cambia nada.
- Un id no numérico o `<= 0` es `400 {"packing": ["Debe ser un id numérico mayor a 0."]}` (EC-987). Un packing que ya no es candidato es `400 {"packing": ["Packing no encontrado o sin acceso."]}`.
- `packings` trae hasta 50. Para buscar entre todos, usa `packings/selector/` (abajo).
- `cliente_nombre` (en `packings`, en `packing` y en `packings/selector/`) es el nombre congelado en el pedido del packing y, sólo si está vacío o en blanco, el del catálogo (#1870; antes, siempre el del catálogo). Mismas consultas.
- **Qué se ofrece**: packings no cancelados, con el pedido sin retener y algún renglón vivo fuera de todo despacho activo (cancelar un despacho libera los suyos). También salen los que no tienen renglones vivos y los de pedidos cancelados, aunque el alta los rechaza (#1538).

**Ejemplo**

- `GET /api/v1/wms/despachos/onboarding/?packing_id=7`

**Respuesta resumida**

```json
{
  "packings": [
    {
      "id": 7,
      "folio": "PAC-000007",
      "pedido": 125,
      "pedido_folio": "PD-000125",
      "cliente_nombre": "Cliente Demo",
      "sucursal": 1,
      "sucursal_nombre": "Matriz",
      "picking": 14,
      "picking_folio": "PICK-000014",
      "almacen": 3,
      "almacen_nombre": "Almacén PT Monterrey",
      "estado": "PENDIENTE"
    }
  ],
  "envios": [
    {
      "id": 5,
      "pedido": 125,
      "transportista": 2,
      "transportista_nombre": "Transportes Demo"
    }
  ],
  "packing": {
    "id": 7,
    "folio": "PAC-000007",
    "pedido": 125,
    "pedido_folio": "PD-000125",
    "cliente": 15,
    "cliente_nombre": "Cliente Demo",
    "sucursal": 1,
    "sucursal_nombre": "Matriz",
    "picking": 14,
    "picking_folio": "PICK-000014",
    "almacen": 3,
    "almacen_nombre": "Almacén PT Monterrey",
    "estado": "PENDIENTE"
  },
  "despacho_detalle": [
    {
      "packing_detalle": 21,
      "picking_detalle": 51,
      "pedido_detalle": 301,
      "pedido_detalle_talla": 990,
      "producto": 22,
      "producto_nombre": "Playera Dry Fit",
      "producto_variante": 91,
      "producto_variante_nombre": "Playera Dry Fit Negra M",
      "talla": 4,
      "talla_nombre": "M",
      "color": 2,
      "color_nombre": "Negro",
      "ubicacion": null,
      "ubicacion_nombre": null,
      "caja": null,
      "caja_numero": null,
      "cantidad_empacada": "3.0000",
      "estado": "PENDIENTE",
      "ya_despachado": false,
      "disponible_para_despacho": true
    }
  ]
}
```

### 1.1) Selector de packings por despachar (EC-987)

- **Endpoint**: `GET /api/v1/wms/packings/selector/`
- **Permiso**: `C-WMS-ENVIO`, el del alta de despacho; sin el código → `403`.
- **Qué trae**: los mismos candidatos que `despachos/onboarding/`, con su alcance, exclusiones y fila, pero sin el tope de 50. Los dos usan la misma función (`DespachoService.packings_candidatos`). El más reciente primero; en empate, el de mayor `id`.
- **Contrato de los selectores de catálogo (EC-886)**: siempre responde `{count, next, previous, results}`. `limit` es 50 por omisión y 500 como máximo; `limit`, `offset` o `ids` inválidos → `400`.
- `q`: contiene, sin distinguir mayúsculas, en el folio del packing, el folio del pedido, el cliente (el nombre guardado en el pedido o el del catálogo, #1926), el almacén de origen del picking, el almacén donde se empacó (`almacen_empaque`, #1928) o el folio del picking. Un byte nulo es `400 {"q": ["No se permiten caracteres nulos."]}`.
- `ids=1,2,3` (máx. 500): solo esos, sin aplicar `q`. A diferencia de EC-886, **no salta las exclusiones**: si un documento ya no es candidato, no sale. Sin `limit`, todos caben en una página.
- 2 consultas, más la de permisos si no eres superusuario ni admin.

### 2) Crear Despacho desde Onboarding

- **Endpoint**: `POST /api/v1/wms/despachos/onboarding/` (o `POST /api/v1/wms/despachos/`)
- **Permiso (EC-986)**: `C-WMS-ENVIO`, con la misma regla y el mismo `403` que el onboarding; se revisa antes que el body.
- **Reintento seguro (#1850)**: `Idempotency-Key` opcional, la misma clave en las dos rutas; misma clave y mismo body → `201` con el despacho ya creado, sin otra SALIDA (ver «Compras - Reintentos seguros»).
- **Objetivo**: registrar qué líneas empacadas salen hacia logística, con o sin `envio` asociado en ese momento.

**Flujo actual**

- Next.js consulta primero el onboarding `GET`.
- El usuario selecciona un `packing`.
- El frontend obtiene los `envios` del mismo pedido y las líneas `packing_detalle` disponibles.
- El backend valida:
  - empresa y sucursal del `packing`
  - acceso del usuario a la sucursal
  - si `envio` viene informado, que pertenezca al mismo pedido y sucursal del `packing`
  - que cada `packing_detalle` pertenezca al `packing`
  - que ningún `packing_detalle` venga repetido; si no, `400 {"despacho_detalle": ["Hay renglones del embarque repetidos. Revisa la captura e inténtalo de nuevo."]}` sin escribir nada (#1825: los ids repetidos van al log del servidor, no a la respuesta)
  - que la línea no haya sido despachada antes
- Si todo es válido, el backend crea `despacho` y sus renglones `despacho_detalle`.

**Paquetería "Otra" y guía por caja**

- `paqueteria_otra` (texto, máx. 60): nombre real de la paquetería.
  - Es obligatorio cuando `paqueteria = "OTRA"`; si falta, la respuesta es `400 {"paqueteria_otra": [...]}`.
  - Con cualquier otra paquetería se ignora y se guarda vacío.
  - `paqueteria_display` regresa ese nombre en lugar de "Otra".
- `guias` (opcional, solo paquetería): `[{"caja": <id de PackingCaja>, "guia": "..."}]`.
  - Lleva una guía por cada caja del embarque, sin cajas de más ni de menos, sin repetir caja ni guía y sin guías vacías. Si no se cumple, la respuesta es `400 {"guias": [...]}`.
  - Con `guias`, `guia` deja de ser obligatoria. Si no viene, `guia` toma la primera de la lista para la columna del listado y la búsqueda.
  - Sin `guias`, el envío sigue con una sola `guia`, como antes (una caja o entrega local).
- Respuesta, detalle y `?vista=lista` traen `guias: [{caja, caja_numero, guia}]` ordenadas por número de caja (`[]` si no hay). Van anotadas en la misma consulta, sin viajes extra a la BD.

**Body con envío**

```json
{
  "packing": 7,
  "envio": 5,
  "despacho_detalle": [
    {
      "packing_detalle": 21
    },
    {
      "packing_detalle": 22
    }
  ]
}
```

**Body sin envío**

```json
{
  "packing": 7,
  "despacho_detalle": [
    {
      "packing_detalle": 21
    },
    {
      "packing_detalle": 22
    }
  ]
}
```

**Campos requeridos**

- `packing`
- `despacho_detalle`

**Campo opcional**

- `envio`

**Validaciones principales**

- El `packing` debe pertenecer a la empresa del usuario.
- Si se envía `envio`, debe pertenecer a la misma empresa del usuario.
- Si se envía `envio`, debe corresponder al mismo `pedido` y `sucursal` del `packing`.
- No se puede despachar un `packing` cancelado.
- Cada línea debe incluir `packing_detalle`.
- Cada `packing_detalle` debe pertenecer al `packing` seleccionado.
- No se puede volver a despachar una línea ya registrada en otro `despacho`.

**Respuesta**

```json
{
  "id": 3,
  "packing": 7,
  "packing_folio": "PAC-000007",
  "packing_estado": "PENDIENTE",
  "pedido": 125,
  "pedido_folio": "PD-000125",
  "cliente": 15,
  "cliente_nombre": "Cliente Demo",
  "sucursal": 1,
  "sucursal_nombre": "Matriz",
  "envio": 5,
  "envio_transportista": 2,
  "envio_transportista_nombre": "Transportes Demo",
  "despacho_detalle": [
    {
      "id": 8,
      "despacho": 3,
      "packing_detalle": 21,
      "picking_detalle": 51,
      "pedido_detalle": 301,
      "pedido_detalle_talla": 990,
      "producto": 22,
      "producto_nombre": "Playera Dry Fit",
      "producto_variante": 91,
      "producto_variante_nombre": "Playera Dry Fit Negra M",
      "talla_id": 4,
      "talla_nombre": "M",
      "color_id": 2,
      "color_nombre": "Negro",
      "sku": "PDF-NEG-M",
      "ubicacion": null,
      "ubicacion_nombre": null,
      "caja": null,
      "caja_numero": null,
      "cantidad_empacada": "3.0000",
      "estado": "PENDIENTE"
    }
  ]
}
```

**Notas para Next.js**

- `producto_nombre`, `sku`, `talla_*` y `color_*` de cada renglón salen de la variante surtida en su picking, con las mismas reglas que `packing_detalle` (#1498): la de catálogo (`producto_variante`) o, en una muestra, su `variante_produccion`. `talla_id` y `color_id` viajan siempre (en `null` si no hay).
- El flujo recomendado es `GET /despachos/onboarding/` -> seleccionar `packing` -> seleccionar `envio` -> `POST /despachos/onboarding/`.
- Si todavía no existe `envio`, frontend puede crear el `despacho` solo con `packing` + `despacho_detalle` y asociar el envío después en otro paso operativo.
- El frontend no necesita recalcular si una línea ya fue despachada; el backend ya devuelve `ya_despachado` y `disponible_para_despacho`.
- `despacho` está ligado a `packing` y opcionalmente a `envio`; `despacho_detalle` está ligado a `packing_detalle`.

### 3) Listar Despachos

- **Endpoint**: `GET /api/v1/wms/despachos/`
- **Descripción**: devuelve los despachos visibles para la empresa y sucursales del usuario autenticado, primero los del packing más reciente (`-packing.created_at`, `-id`).
- **Permiso (EC-986)**: `R-WMS-ENVIO`, el código de `/wms/shipping` en el frontend (`R-WMS` solo abre el módulo). Superusuario y admin de empresa pasan siempre; sin el código → `403`.
- **Alcance**: la empresa activa (`user.empresa`), superusuario incluido; dentro de ella el superusuario y el admin ven todas las sucursales y el resto `sucursales_permitidas()`, por la sucursal del packing. Fuera de alcance → `[]` en el listado, `404` en el detalle.
- **Sin parámetros**: arreglo completo, cada fila con la forma del detalle (`despacho_detalle` anidado), como siempre.
- **Modo servidor (EC-986, `wms/api/despachos_listado.py`; mismo mecanismo que pickings)**, combinables entre sí:
  - `vista=lista`: filas ligeras. Otro valor se ignora.
  - `limit` (máx. 500) y `offset`: responde `{count, next, previous, results}`; `count` cuenta el conjunto filtrado. Sin `limit`, arreglo. `limit` u `offset` inválidos → `400`. **`vista` y `limit` no dependen uno del otro.**
  - `search`: contiene, en el folio del packing o del pedido, el nombre actual del cliente, la guía, la etiqueta de transporte o el nombre del chofer. Varias palabras: cada una debe coincidir en algún campo.
  - `ordering`: `id`, `packing_folio`, `fecha_creacion`, `cliente` (por `"{pedido_folio} {cliente_nombre}"`; los pedidos sin folio, al final en ambas direcciones), `transporte` (por `"{etiqueta} {chofer_nombre}"`), `guia` y `contenido` (por `piezas`, incluidos los cancelados); `-` para descendente y varios separados por coma. Los nulos van al final en ambas direcciones y el desempate es `id` en la dirección del primer campo (se acepta `-id` explícito). Un campo fuera de la lista se ignora; antes, `ordering=despacho_detalle` repetía el despacho por cada renglón.
- **Listado estricto (#1861)**: un parámetro que el listado no soporta → `400 {"parametros": ["Parámetros no soportados: pedido. Soportados: cliente, con_guia, entregado, estado, limit, mes, offset, ordering, packing, packing_id, piezas_max, piezas_min, search, transporte, vista."]}`. Antes se ignoraba con `200` y la respuesta parecía filtrada (`?packing=` devolvía todos los despachos visibles). `format` siempre pasa. No aplica al detalle, a `filtros/`, a `onboarding/` ni a las acciones. Solo se validan los nombres: un valor que el filtro ignora (`estado=OTRO`, `vista=otra`) sigue igual.
- **Costo**: con `vista=lista`, 1 consulta, o 2 con `limit`; la fila completa sigue en 2 (3 con `limit`). Un usuario que no es superusuario ni admin suma 1, la de sus permisos (las sucursales ya no cuestan una aparte).

**Etiqueta de transporte** (búsqueda y orden) y su valor en `transporte` (filtro y opciones); gana la primera que se cumple:

| Caso | Etiqueta | Valor |
|---|---|---|
| `tipo_envio = LOCAL` | `Local` | `LOCAL` |
| Con `paqueteria` | su `paqueteria_display` | su código (`ESTAFETA`, `FEDEX`, `DHL`, `PAQUETEXPRESS`, `UPS`, `99MINUTOS`, `OTRA`) |
| Sin paquetería y con guía | `Paquetería` | `PAQUETERIA` |
| Lo demás | `Sin dato` | `SIN_DATO` |

**Filtros** (solo en el listado; no afectan el detalle ni las acciones). Vacío = sin filtro; en los nuevos, un valor inválido → `400 {"<filtro>": ...}`:

| Parámetro | Regla |
|---|---|
| `estado` | `ACTIVO` o `CANCELADO`; otro valor se ignora. Un entregado sigue `ACTIVO` |
| `entregado` | `true`/`false`: con o sin `fecha_entrega`; otro valor → `400` |
| `mes` | `AAAA-MM`: mes de `fecha_creacion` en hora de México. Sin fecha, no entra en ningún mes |
| `cliente` | Id del cliente del pedido |
| `packing` | Id del packing (#1861). `packing_id` es su alias, como en `onboarding/`; con los dos manda `packing`. Entero mayor a 0: otro valor → `400 {"packing": ["Debe ser un entero válido."]}` o `{"packing": ["Debe ser un entero mayor a 0."]}` (con `packing_id`, esa clave). Se aplica después del alcance: un packing de otra empresa o de una sucursal no permitida → `[]`. Antes se ignoraba |
| `transporte` | Uno o varios valores de la tabla anterior, separados por coma (mayúsculas) |
| `con_guia` | `true`/`false`: la guía tiene texto o no (los espacios no cuentan) |
| `piezas_min`, `piezas_max` | Mínimo **inclusivo** y máximo **exclusivo**, hasta 4 decimales. Con cualquiera de los dos no salen los cancelados |

Fila de `vista=lista` (mismos nombres y valores que el detalle, más `piezas`, `lineas` y `cajas`):

```json
{
  "id": 54,
  "estado": "ACTIVO",
  "packing_folio": "PACK-000007",
  "fecha_entrega": null,
  "fecha_creacion": "2026-11-30T08:06:14.744925-06:00",
  "usuario_nombre": "Ana López",
  "pedido": 120,
  "pedido_folio": "PED-000120",
  "cliente_nombre": "Cliente",
  "tipo_envio": "PAQUETERIA",
  "paqueteria_display": "FedEx",
  "guia": "GUIA-77",
  "chofer_nombre": null,
  "piezas": 51.0,
  "lineas": 3,
  "cajas": 2
}
```

- `piezas` (número): Σ `cantidad_empacada` de los renglones; `lineas`: cuántos renglones; `cajas`: `caja_numero` distintos, sin contar los renglones sin caja. Un despacho cancelado conserva sus totales.

### 3.1) Opciones de los filtros de Envíos (EC-986)

- **Endpoint**: `GET /api/v1/wms/despachos/filtros/?estado=ACTIVO`
- **Permiso**: `R-WMS-ENVIO`.
- **Descripción**: los valores presentes en los despachos visibles con ese `estado` (sin él, o con otro valor, todos). Ignora los demás filtros, `search` y la paginación. Una consulta (más la de permisos).

```json
{
  "mes": [{"value": "2026-11", "label": "Noviembre 2026"}],
  "clientes": [{"id": 9, "nombre": "Cliente"}],
  "transportes": [{"value": "FEDEX", "label": "FedEx"}, {"value": "SIN_DATO", "label": "Sin dato"}]
}
```

- `mes`: el más reciente primero, en hora de México. `clientes`: uno por id (los homónimos salen por separado), con su nombre actual y en orden alfabético. `transportes`: por etiqueta.

### 4) Detalle de Despacho

- **Endpoint**: `GET /api/v1/wms/despachos/{id}/`
- **Descripción**: devuelve encabezado y `despacho_detalle` del despacho registrado. Los parámetros del listado no lo afectan.
- **Permiso (EC-986)**: `R-WMS-ENVIO`.

---

## 🚫 WMS - Cancelaciones (picking, packing, despacho y reversa de TR)

Cancelar **no borra**: el documento conserva su folio, queda en estado cancelado y guarda `motivo_cancelacion`, `fecha_cancelacion` y `cancelado_por` (también un `AuditoriaEvento` con `accion="CANCELAR"` y su renglón en la bitácora de documentos). Lo que ya tocó el inventario se revierte con un movimiento contrario; el kardex nunca se edita.

**Comunes a los cuatro endpoints**

- Método `POST`, body `{"motivo": "texto"}` (obligatorio; más de 500 caracteres → `400 {"motivo"}`, ya no se corta). Sin motivo → `400 {"motivo": "Indica el motivo de la cancelación."}`.
- Permiso: superuser, admin de empresa, departamento de **mesa de control** (`MESACONTROL`) o la clave `WMS-CANCELAR` (rol o GRANT). Sin permiso → `403`.
- Documento de otra empresa o sucursal no visible → `404`.
- **Orden obligatorio, de atrás hacia adelante:** despacho → packing → picking. Si hay un documento posterior vivo, `400` con su folio (p. ej. `{"packing": "Tiene despachos activos: 54. Cancélalos primero."}`).
- Repetir la cancelación → `400` ("ya está cancelado").
- El pedido (`POST /api/v1/ventas/pedidos/{id}/cancelar/`) sigue exigiendo que sus pickings y packings estén cancelados; con estos endpoints ya se puede.

| Endpoint | Cuándo se puede | Qué pasa | Respuesta |
|---|---|---|---|
| `POST /api/v1/wms/despachos/{id}/cancelar/` | `estado = ACTIVO` y **sin `fecha_entrega`** (entregado → `400 {"despacho": "El despacho ya se entregó; registra una devolución."}`, #1361) | `estado → CANCELADO`. Las prendas regresan al almacén con una **ENTRADA** ligada al despacho que espeja su SALIDA renglón por renglón, al mismo costo. Sus líneas vuelven a estar disponibles en `despachos/onboarding/` y el packing deja de contar como despachado. Despachos antiguos sin SALIDA se cancelan sin movimiento. | `200` despacho (`DespachoSerializer`) |
| `POST /api/v1/wms/packings/{id}/cancelar/` | Sin despachos `ACTIVO` | `estado → CANCELADO` y sus líneas también. No mueve inventario. El picking vuelve a quedar por empacar. | `200` packing (`PackingSerializer`) |
| `POST /api/v1/wms/pickings/{id}/cancelar/` | Sin packing vivo y sin órdenes de bordado/reflejante/corte de manga vivas ligadas al picking; con las prendas completas en su `almacen_actual` (ver abajo) | `estado → "Cancelado"`, líneas `CANCELADA`, reservas activas `LIBERADA`. Las piezas vuelven a estar pendientes de surtir y sus prendas **regresan al almacén del que salieron** con una TR de retorno, en la misma transacción (ver abajo). | `200` picking (`PickingSerializer`) + `transferencia_retorno` |
| `POST /api/v1/wms/transferencias/{id}/revertir/` | TR `COMPLETADA`, que no sea reversa ni esté revertida, y que sea manual o de un picking **ya cancelado**; si es de un picking, que sea **la última TR viva de su cadena** (ver abajo) | Crea la TR inversa (destino → origen, mismas piezas, **folio propio**, `reversa_de` = la original) y la original queda `CANCELADA`. Si es de un picking, el picking queda en el origen de la TR revertida (ver abajo). Si el almacén destino ya no tiene las piezas → `400 {"transferencia"}` de inventario insuficiente. Si después de la TR algo ajeno movió esos SKU en el almacén destino (otra TR que no sea de la cadena del mismo picking, picking, despacho —salvo uno ya **cancelado** del mismo picking, cuya salida y reintegro se compensan—, recepción o ajuste) → `400 {"transferencia": "Después de TR-… hubo movimientos ajenos…"}` (#1362): haz una TR manual o un ajuste. | `201 {"original": {...}, "reversa": {...}}` (forma del listado de TR) |

**Entrega del despacho (#1361)** — `POST /api/v1/wms/despachos/{id}/entregar/`, body `{"recibio": "Nombre", "fecha_entrega": "2026-11-24T10:00:00-06:00"}` (ambos opcionales; sin fecha, ahora). `400` si la fecha es futura o anterior al alta del despacho (o de su packing en los antiguos), y si `recibio` pasa de 150 caracteres (ya no se corta). Permiso `C-WMS-ENVIO`. Llena `fecha_entrega`, `entregado_por` y `recibio` (vienen en `DespachoSerializer`, con `entregado_por_nombre` desde EC-979: nombre o correo, `null` sin entrega; `fecha_entrega` también en `despachos[]` de `ventas/pedidos/{id}/documentos/`) y deja un `AuditoriaEvento` `ENTREGAR`. Una sola vez (`400` si ya está entregado o cancelado). Un despacho entregado ya no se cancela: es una devolución.

**Rastreo en la paquetería (EC-1120)** — `GET /api/v1/wms/despachos/{id}/rastreo/`, permiso `R-WMS-ENVIO`, mismo alcance que el detalle. Solo envíos por paquetería DHL; consulta DHL bajo demanda (a lo más una guía por petición) y guarda el último rastreo por guía. Informativo: no llama a `entregar/` ni cambia el despacho. Contrato, estatus, límites y errores en `DOCS/integraciones/dhl.md`.

**Retorno de las prendas al cancelar el picking**

- Cancelar el picking crea una TR propia, **«Retorno del picking PK-… por cancelación: {motivo}»**, ligada al picking (`Transferencia.picking`). Sale de donde están hoy las prendas (`almacen_actual`, también si el picking se trasladó con `trasladar/`) y va al almacén del que salieron: el origen de la primera TR viva del picking, en la práctica **ALM-00**. Es **una sola TR**, aunque haya traslados, con la `cantidad_asignada` de las líneas vivas (lo mismo que mueve `trasladar/`). Las TR del alta y de los traslados quedan `COMPLETADA`: son lo que pasó.
- El picking queda como tras un traslado: `almacen` = ese origen, `almacen_destino = null`, `transferencia` = la TR de retorno (`transferencia_folio`), así que `almacen_actual` (detalle, listado y filtro `?almacen_actual=`) dice dónde están sus prendas. Se agrega una nota en `observaciones`, y el `AuditoriaEvento` `CANCELAR` del picking guarda `almacen_id`, `almacen_destino_id` y `transferencia_id` de antes y la `transferencia_retorno` (`id`, `folio`, almacenes).
- Respuesta: el picking más `"transferencia_retorno": {"id": 512, "folio": "TR-A-000512"}`, o `null` si no había qué regresar: picking sin TR viva (anterior a las TR o que no movió prendas) o con las prendas ya en ese almacén.
- **Si en `almacen_actual` no están completas las prendas** (alguien movió o ajustó piezas de esos SKU) → `400 {"picking": "No se puede cancelar: en APARTADOS no están completas las prendas del picking para regresarlas a PRODUCTO TERMINADO (SKU-123: hay 2 de 4). Cuadra la existencia de APARTADOS y vuelve a cancelar."}` y no se cancela ni se mueve nada. No hay retorno parcial: regresar menos dejaría piezas por surtir que nunca volvieron, y tomar las que haya del SKU podría llevarse las de otro picking. Otra causa de la TR (p. ej. sin acceso a la sucursal de un almacén) → `400 {"picking": "No se puede cancelar: no se pudieron regresar las prendas a …"}`.
- Con packing vivo sigue siendo `400`: primero se cancela el packing (y antes su despacho).
- Revertir después una TR del picking: la de retorno es la última TR viva de su cadena, así que la del alta o la de un traslado responden `400 "… Revierte primero TR-…"` (no se devuelve dos veces). `revertir/` sigue sirviendo para los pickings cancelados **antes** de este cambio, cuyas prendas se quedaron en el destino.

**Reversa de las TR de un picking (EC-949)**

- Un picking acumula TR: la del alta y una por cada `trasladar/`. Se revierten **de la más nueva a la más vieja**: una TR se revierte sólo si no existe otra TR del mismo picking con `id` mayor, `COMPLETADA` y que no sea reversa (las revertidas quedan `CANCELADA` y sus reversas no cuentan). Si no → `400 {"transferencia": "Sólo se revierte la última TR del picking PK-A-000012. Revierte primero TR-A-000031."}`. Revertir una TR vieja movería del destino piezas que ya no están ahí, o piezas ajenas del mismo SKU.
- El picking de la TR es `Transferencia.picking` o, en TR anteriores sin esa liga, el picking cuyo `transferencia` es ella (también le aplica la regla de "picking vivo"). Una TR sin picking es manual y no tiene cadena.
- Una TR sin liga a su picking que no se puede resolver así, pero cuyo texto es el de una TR de picking (`Traspaso del picking …` / `Traslado del picking …`, p. ej. el alta de un picking anterior a EC-916 que después se trasladó), no se revierte como manual → `400 {"transferencia": "La TR TR-A-000007 es de un picking pero no está ligada a él. No se puede revertir hasta ligarla a su picking."}`.
- Si la TR o su picking cambian mientras se revierte (otro proceso la liga a un picking, o el picking se borra) → `400 {"transferencia": "La TR cambió mientras se revertía. Intenta de nuevo."}`.
- Al revertir, `almacen` del picking pasa al **origen de la TR revertida**, que es donde quedan sus prendas; `almacen_destino` y `transferencia` no cambian. El picking revertido siempre está cancelado, así que esto es sólo para mostrar dónde quedaron las prendas: `almacen_actual` (detalle y listado), el filtro `GET /pickings/?almacen_actual=` y `picking_almacen` de sus packings (cancelados). Tras revertir el traslado quedan en el almacén de antes del traslado; tras revertir también el alta, en el origen del alta. El `AuditoriaEvento` de la reversa guarda `picking_almacen_id` antes y después.

**Campos nuevos en las respuestas**

- Picking, packing, despacho y TR (listado y detalle): `motivo_cancelacion` (`""` si no), `fecha_cancelacion` (`null`), `cancelado_por` (id o `null`) y `cancelado_por_nombre` (nombre completo o, si no tiene, su correo; `null` si no está cancelado).
- Despacho: `estado` (`ACTIVO` | `CANCELADO`). `GET /api/v1/wms/despachos/?estado=ACTIVO` filtra el listado; sin parámetro, todos. Entregar no cambia `estado`: `?entregado=true|false` filtra por `fecha_entrega` con valor o `null` (otro valor → `400`); pendientes de entrega = `?estado=ACTIVO&entregado=false`.
- TR (listado, detalle y respuesta de `revertir/`): `reversa_de` + `reversa_de_folio` (la TR que esta deshace) y `reversa` + `reversa_folio` (la TR que deshizo a esta); `null` si no hay.
- Trazabilidad del pedido: `despachos[].estado` y `despachos[].motivo_cancelacion`.
- Valores de estado cancelado: picking `"Cancelado"`; packing y despacho `"CANCELADO"`; TR `"CANCELADA"`.

**Ejemplo**

```http
POST /api/v1/wms/despachos/54/cancelar/
{"motivo": "El cliente cambió la dirección de entrega"}
```
```json
{"id": 54, "estado": "CANCELADO", "motivo_cancelacion": "El cliente cambió la dirección de entrega",
 "fecha_cancelacion": "2026-11-24T19:02:11Z", "cancelado_por": 7, "cancelado_por_nombre": "Ana López",
 "packing": 62, "packing_folio": "PACK-000018", "...": "..."}
```

## 🏷️ WMS - Etiquetas RFID

Conector oficial para que Next.js genere etiquetas con ZPL (gráfico + barcode + EPC), y registre trazabilidad de cada impresión.
La fuente de verdad (producto, SKU, EPC, ZPL, usuario, impresora, estatus) vive en backend.
El frontend selecciona la impresora, envía el ZPL vía Zebra Browser Print y notifica el resultado.

**Integración del lado cliente (Zebra Browser Print)**

- **Origen y descarga**: Zebra Browser Print es utilería de Zebra Technologies instalada localmente en la estación de trabajo.
  - Instalador y documentación oficial: https://www.zebra.com/us/en/support-downloads/software/printer-software/browser-print.html
- **Librería cliente**: la sirve el propio frontend Next.js (SDK de Zebra copiado en su repo). El backend no la sirve.
- **Modo de uso en Next.js**: cargar dicha librería en el contexto del modal y usar su API (`BrowserPrint.getDefaultDevice`, `device.send(zpl)`)
  para enviar cada ZPL directamente a la impresora detectada (USB / red). El nombre y dirección de la impresora que devuelve Browser Print
  se persisten en el backend a través del `POST onboarding`.

**Flujo onboarding recomendado (1 endpoint / 1 modal)**

```
ETAPAS DEL MISMO GET/POST:
  1) ABRIR MODAL SIN TEXTO
       GET  onboarding() → {"tiene_seleccion": false, "resultados": [...primeros registros sugeridos...]}

  2) USUARIO ESCRIBE SKU / TEXTO DE BUSQUEDA
       GET  onboarding(?q="RAYAS THAI") → {"tiene_seleccion":false, "resultados": [filtrados...]}
       → pinta la lista con el texto del campo "label"

  3) SELECCIONAR UN PRODUCTO/VARIANTE + DEFINIR CANTIDAD
       GET  onboarding(?variante=155&cantidad=5&rfid_mode=true)
       → RESPONSE CONTIENE PREVIEW COMPLETO CON UN ZPL INDIVIDUAL YA ARMADO POR ETIQUETA:
          {"tiene_seleccion": true,
           "preview": {
              "preview_data": {...},
              "zpl_individual": ["^XA...^FS...EPC1...^XZ", "^XA...EPC2...^XZ", ...],
              "etiquetas": [{"epc":"...","n":1,...}, ...]
            }
          }
       → el frontend itera sobre preview.zpl_individual[] y envía cada cadena
         a Browser Print vía `device.send(zpl)`.

  4) AL TERMINAR IMPRESION
       POST onboarding(
         {"producto_variante":155, "cantidad":5, "rfid_mode":true,
          "printer_name":"ZD621R-203dpi", "printer_address":"192.168.1.154",
          "status":"EXITO", "zpl_enviado":"<primer zpl>", "observaciones":"",
          "etiquetas": [opcional, mismo arreglo del preview con los EPC reales usados]
         }
       )
       → 201 CREATED → se crea el registro de impresión + sus detalles EPC.
       → el listado de impresiones `GET /api/v1/wms/etiquetas-rfid/` devuelve el nuevo registro.
```

---

### 0) Onboarding IMPRESIÓN RÁPIDA (modal 1 URL)

- **Endpoint**: `GET /api/v1/wms/etiquetas-rfid/onboarding/`
- **Alias de escritura**: `POST /api/v1/wms/etiquetas-rfid/onboarding/`
- **Descripción**: flujo único simple de 4 pasos (abrir / buscar / preview / imprimir / registrar).
  Internamente reúne: buscador de variantes/productos (mismos filtros Q de QA `imprimir_etiqueta_workspace`),
  preview de ZPL completo y registro de trazabilidad (misma escritura de `registrar-impresion`).

**Query params GET**

- `q`: texto libre, filtra buscador por SKU / nombre / código / cod_proscai.
- `variante` o `variante_id`: ID de `ProductoVariante` seleccionada. Al mandar este param, el GET devuelve `tiene_seleccion=true` + `preview` completo.
- `producto` o `producto_id`: ID de `Producto` si no hay variante.
- `cantidad`: entero opcional de `1` a `10000`, default `1` (ausente o vacío). Misma validación que el POST (EC-989): `0`, negativos, texto, decimales o más de `10000` → `400 {"cantidad": ["..."]}` con el mismo mensaje que el POST, aunque no haya selección.
- `rfid_mode`: boolean `true|false`, default `true`.

**Errores GET**: `cantidad` inválida → `400 {"cantidad": [...]}` (el motivo, como arriba). Variante o producto inexistente o de otra empresa → `400` con el cuerpo vacío del caso 1 más `"error": "Solicitud inválida. Verifica los datos enviados."`.

**Respuestas GET shape**

```json
// Caso 1) modal abierto sin seleccionar nada / solo busqueda
{
  "q": "",
  "resultados": [
    {
      "tipo": "variante",
      "id": 155,
      "producto_variante_id": 155,
      "producto_id": 91,
      "label": "10005032XC - CAMISA MANGA LARGA RAYAS THAI PREMIUM · VINO · 2XC",
      "sku": "10005032XC",
      "color_nombre": "VINO",
      "talla_nombre": "2XC"
    }
  ],
  "sucursal_ids": null,
  "tiene_seleccion": false,
  "preview": null
}

// Caso 2) ya seleccionó variante=155 & cantidad=3 → preview COMPLETO CON ZPLs listos
{
  "q": "",
  "resultados": [...resultados sugeridos...],
  "tiene_seleccion": true,
  "mensaje": "Next.js: iterar preview.zpl_individual[] y enviar cada ZPL a Browser Print. Al terminar hacer POST a este mismo endpoint.",
  "preview": {
    "cantidad": 3,
    "rfid_mode": true,
    "preview_data": { ... },
    "zpl_normal": "...",
    "zpl_rfid_first": "...",
    "zpl_individual": [
      "^XA...^FDEPC1...^XZ",
      "^XA...^FDEPC2...^XZ",
      "^XA...^FDEPC3...^XZ"
    ],
    "etiquetas": [
      {"n": 1, "epc": "...", "serial": "0001", "barcode_value": "10005032XC"},
      {"n": 2, "epc": "...", "serial": "0002", "barcode_value": "10005032XC"},
      {"n": 3, "epc": "...", "serial": "0003", "barcode_value": "10005032XC"}
    ]
  }
}
```

**POST onboarding (registrar impresión tras imprimir)**

Mismo save que `registrar-impresion` tradicional. Para que Next.js no tenga que armar nada raro,
aquí está el body mínimo listo para pegar del modal:

```json
{
  "producto_variante": 155,
  "cantidad": 3,
  "rfid_mode": true,
  "printer_name": "ZD621R-203dpi",
  "printer_address": "192.168.1.154",
  "status": "EXITO",
  "zpl_enviado": "^XA... (primer zpl que salió, opcional para auditoría)",
  "observaciones": ""
}
```

Campos opcionales avanzados (no necesarios para el flujo simple):

- `producto`: XOR con `producto_variante`, para productos base sin variantes.
- `etiquetas`: array de `{epc, barcode_value, serial}` con los EPC reales usados.
  **Si no lo mandas backend genera los EPCs automáticamente igual que el preview.**
- Si el frontend envía `etiquetas` debe traer exactamente `cantidad` renglones.

**Respuesta 201 de POST** (#1488): la fila ligera del listado (`GET /api/v1/wms/etiquetas-rfid/`), con los mismos campos y en el mismo orden, **sin `etiquetas` ni `zpl_enviado`** (con `cantidad` = 10 000 eran ~2.4 MB de EPC). Los EPC creados y el ZPL se piden a `GET /api/v1/wms/etiquetas-rfid/{id}/`.
La impresión ya quedó registrada y se verá en `GET /api/v1/wms/etiquetas-rfid/` (`/wms/rfid-labels` del ERP).

---

### 0-bis) Buscador de SKU / Producto (endpoint de bajo nivel; si no usas onboarding)

- **Endpoint**: `GET /api/v1/wms/etiquetas-rfid/buscar/`
- **Descripción**: buscador simple y ligero (mismo criterio Q que QA onboarding).
  El onboarding ya lo usa internamente, así que si armaste el modal de onboarding
  **no necesitas llamarlo aparte**. Está expuesto por si algún día hacen otra UI más granular.

---

### 1) Preview de Etiquetas

- **Endpoint**: `GET /api/v1/wms/etiquetas-rfid/preview/`
- **Descripción**: genera payload de preview para impresión de etiquetas (variante o producto base).
- **Autenticación**: sesión/Token del usuario; respeta empresa y sucursales permitidas.

**Query params**

- `variante` o `variante_id`: ID de `ProductoVariante` (si el producto usa variantes).
- `producto` o `producto_id`: ID de `Producto` (si no existen variantes).
- `cantidad`: opcional, entero de `1` a `10000`, default `1` (ausente o vacío). Inválida o arriba del tope → `400 {"cantidad": ["..."]}`, mismo campo y mensaje que el POST (EC-989).
- `rfid_mode`: opcional, `true|false`, default `true`. Si `false`, solo gráfico + barcode.

**Ejemplo**

- `GET /api/v1/wms/etiquetas-rfid/preview/?variante=135&cantidad=2&rfid_mode=true`

**Respuesta resumida**

```json
{
  "empresa": 1,
  "sucursal": 1,
  "cantidad": 2,
  "rfid_mode": true,
  "producto": {
    "id": 10,
    "nombre": "CAMISA MANGA LARGA RAYAS THAI PREMIUM",
    "codigo": "1000",
    "cod_proscai": null
  },
  "producto_variante": {
    "id": 135,
    "sku": "1000700CH",
    "nombre": null,
    "color": "AZUL",
    "talla": "CH"
  },
  "preview_data": {
    "header": "SKU 1000700CH · CAMISA MANGA LARGA RAYAS THAI PREMIUM",
    "title": "CAMISA MANGA LARGA RAYAS THAI PREMIUM",
    "primary_line": "SKU: 1000700CH",
    "secondary_line": "AZUL / CH",
    "meta_line": "COD: 1000",
    "barcode_value": "1000700CH"
  },
  "zpl_normal": "^XA\\n^PW799\\n...^XZ",
  "zpl_rfid_first": "^XA\\n^PW799\\n...^RFW,E,,N\\n^FDE280...^FS\\n...^XZ",
  "etiquetas": [
    {
      "n": 1,
      "epc": "E2806894FFFFFFFF0001ABCD",
      "serial": "0001",
      "barcode_value": "1000700CH"
    },
    {
      "n": 2,
      "epc": "E2806894FFFFFFFF0002E123",
      "serial": "0002",
      "barcode_value": "1000700CH"
    }
  ]
}
```

**Notas**

- `zpl_normal`: ZPL sin RFID; solo gráfico y barcode. Útil para validar layout en impresoras no RFID.
- `zpl_rfid_first`: ejemplo completo de la **primera** etiqueta con EPC codificado. Útil como referencia, pero para imprimir `cantidad > 1` el frontend debe generar un ZPL por etiqueta, usando el `epc` de cada renglón en `etiquetas[]`.
- El backend valida acceso: si la variante/producto no pertenece a la empresa del usuario devuelve `400`.

---

### 2) Registrar Impresión (Trazabilidad)

- **Endpoint**: `POST /api/v1/wms/etiquetas-rfid/registrar-impresion/`
- **Alias**: `POST /api/v1/wms/etiquetas-rfid/`
- **Descripción**: guarda en DB el encabezado de impresión + detalle de cada EPC, para trazabilidad y para que después Fase 4 cruce estas etiquetas con lecturas en recepciones/picking/packing.
- **Autenticación**: sesión/Token del usuario.

**Body mínimo (backend genera EPCs automáticamente)**

```json
{
  "producto_variante": 135,
  "cantidad": 2,
  "rfid_mode": true,
  "printer_name": "ZD621R-203dpi",
  "printer_address": "192.168.1.154",
  "status": "EXITO",
  "zpl_enviado": "^XA...^XZ",
  "observaciones": "Impreso desde Next.js vía Browser Print"
}
```

**Body completo (frontend envía sus propios EPCs, recomendado para producción)**

```json
{
  "producto_variante": 135,
  "cantidad": 2,
  "rfid_mode": true,
  "printer_name": "ZD621R-203dpi",
  "printer_address": "192.168.1.154",
  "status": "EXITO",
  "zpl_enviado": "^XA...^XZ",
  "observaciones": "Reimpresión de etiquetas para pedido 125",
  "etiquetas": [
    {
      "epc": "E2806894FFFFFFFF0001ABCD",
      "barcode_value": "1000700CH",
      "serial": "0001"
    },
    {
      "epc": "E2806894FFFFFFFF0002E123",
      "barcode_value": "1000700CH",
      "serial": "0002"
    }
  ]
}
```

**Campos**

- `producto_variante` XOR `producto`: **obligatorio uno de los dos**.
- `cantidad`: opcional, entero de `1` a `10000`, default `1`; fuera de rango → `400 {"cantidad": ["..."]}`.
- `rfid_mode`: opcional, default `true`. Si `false`, no se crean renglones en `etiquetas_rfid_detalle`.
- `printer_name`, `printer_address`: opcionales, útiles para auditoría.
- `status`: opcional, `PENDIENTE|EXITO|FALLIDO`, default `PENDIENTE`.
- `zpl_enviado`, `observaciones`: opcionales.
- `etiquetas[]`: opcional. Si lo envía el frontend, debe tener exactamente `cantidad` renglones y cada uno su `epc`. Si no lo envía, backend genera los EPCs automáticamente.

**Respuesta 201** (#1488): la fila ligera del listado, sin `etiquetas` ni `zpl_enviado` (siguen en `GET {id}/`).

```json
{
  "id": 42,
  "folio": "LAB-000042",
  "empresa": 1,
  "sucursal": 1,
  "usuario": 5,
  "producto": 10,
  "producto_variante": 135,
  "producto_nombre": "CAMISA MANGA LARGA RAYAS THAI PREMIUM",
  "producto_variante_nombre": null,
  "sku": "1000700CH",
  "codigo_producto": "1000",
  "cantidad": 2,
  "rfid_mode": true,
  "printer_name": "ZD621R-203dpi",
  "printer_address": "192.168.1.154",
  "status": "EXITO",
  "observaciones": "Impreso desde Next.js vía Browser Print",
  "created_at": "2026-07-31T20:30:00Z",
  "updated_at": "2026-07-31T20:30:00Z"
}
```

---

### 3) Listar Impresiones

- **Endpoint**: `GET /api/v1/wms/etiquetas-rfid/`
- **Descripción**: listado ligero (EC-989) de las impresiones visibles, la más reciente primero (`-created_at`, `-id`). Cada fila trae los campos del detalle con los mismos nombres y en el mismo orden, **sin `etiquetas` ni `zpl_enviado`**: `id`, `folio`, `empresa`, `sucursal`, `usuario`, `producto`, `producto_variante`, `producto_nombre`, `producto_variante_nombre`, `sku`, `codigo_producto`, `cantidad`, `rfid_mode`, `printer_name`, `printer_address`, `status`, `observaciones`, `created_at`, `updated_at`. Los EPC y el ZPL se piden al detalle `{id}/`.
- **Paginación opcional** (`PaginacionOpcionalLimitOffset`): sin `?limit=` regresa el arreglo completo; con `?limit=&offset=` regresa `{count, next, previous, results}` (`limit` topado en 500; `limit` u `offset` inválidos → `400`).
- **Modo servidor** (EC-989, `wms/api/etiquetas_rfid_listado.py`; mismo mecanismo que encuadres RFID y pickings), combinables entre sí y con la paginación (`count` cuenta el conjunto filtrado):

  | Parámetro | Valores | Notas |
  |---|---|---|
  | `search` | texto libre | Contiene, sin distinguir mayúsculas, en folio (`LAB-000042`, también parcial: `42`), SKU de la variante, nombre del producto y nombre de la variante. Varias palabras separadas por espacio: deben aparecer todas (cada una en cualquiera de los campos). |
  | `status` | `PENDIENTE`, `EXITO`, `FALLIDO`; varios por coma (`PENDIENTE,FALLIDO`) | Sin distinguir mayúsculas. Vacío = sin filtro. Otro valor → `400 {"status": ["Estatus inexistente. Usa PENDIENTE, EXITO o FALLIDO."]}`. |
  | `ordering` | `folio`, `sku`, `producto_nombre`, `producto_variante_nombre`, `cantidad`, `status`, `created_at`, `id`; `-` para descendente; varios por coma | `folio` ordena por `id`. Desempate: el `id` que se mande (`ordering=cantidad,-id`, como hace `useServerTable` con `tiebreaker: "-id"`); si no se manda, `id` en la dirección del primer campo. `sku` y `producto_variante_nombre` vacíos (impresión por producto) van al final en ambas direcciones. Un campo fuera de la lista se ignora. Sin `ordering`: `-created_at`, `-id`. |

  Ejemplo: `GET /api/v1/wms/etiquetas-rfid/?search=polo&status=EXITO&ordering=-created_at&limit=20&offset=0`. Los tres solo aplican al listado: en el detalle `{id}/` se ignoran.
- **Alcance**: empresa activa del usuario, superusuario incluido; superusuario y admin de empresa ven todas sus sucursales, el resto `sucursales_permitidas()`. Sin empresa: `[]`. La búsqueda y el orden corren sobre ese conjunto (los JOIN son al producto y variante de cada impresión), así que nunca traen ni delatan impresiones de otra empresa.
- **Consultas**: 1 fija (2 con `?limit=`, por el `count`), con o sin `search`/`status`/`ordering`.

### 4) Detalle de Impresión

- **Endpoint**: `GET /api/v1/wms/etiquetas-rfid/{id}/`
- **Descripción**: detalle completo de una impresión: los campos del listado más `zpl_enviado` (con el bloque RFID vigente, listo para reimprimir) y `etiquetas[]` con todos sus EPC (`id`, `impresion`, `epc`, `barcode_value`, `serial`, `estado`, `leida_at`, `created_at`, `updated_at`). Mismo shape que la respuesta `201` del POST. Mismo alcance que el listado: una impresión de otra empresa o de una sucursal ajena → `404`. 2 consultas fijas.

---

### 5) Checklist de integración Next.js

| Paso | Acción                                                                                                                                                                                                                                                                                |
| ---- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1    | Abrir modal y consultar `GET /api/v1/wms/etiquetas-rfid/onboarding/` para obtener resultados iniciales.                                                                                                                                                                               |
| 2    | Buscar texto: `GET /api/v1/wms/etiquetas-rfid/onboarding/?q=<texto>`. Renderizar la lista con el campo `label`.                                                                                                                                                                       |
| 3    | Seleccionar variante/producto y cantidad, consultar `GET /onboarding/?variante=X&cantidad=N&rfid_mode=true` (o `?producto=Y`). Usar `preview.zpl_individual[]` como fuente de ZPL.                                                                                                    |
| 4    | Cargar Zebra Browser Print (SDK incluido en el frontend), detectar impresora (`BrowserPrint.getDefaultDevice` o listado de dispositivos) y enviar cada ZPL individual con `device.send(zpl)`.                                                             |
| 5    | Al finalizar el envío de las etiquetas, registrar la operación con `POST /api/v1/wms/etiquetas-rfid/onboarding/`: `producto_variante`, `cantidad`, `rfid_mode`, `printer_name`, `printer_address`, `status`. Enviar opcionalmente el arreglo `etiquetas[]` con los EPC reales usados. |
| 6    | Actualizar el listado de impresiones en pantalla a partir de `GET /api/v1/wms/etiquetas-rfid/`.                                                                                                                                                                                       |

---

## 🛰️ WMS - Scanner / Lector RFID (Next.js)

Lector oficial para consumir lecturas desde el hardware Zebra FX (FX7500 / FX9600) y **hacer MATCH automático** contra las etiquetas impresas (EtiquetaRFIDDetalle).
El frontend (Next.js) NO habla directamente con el lector FX. El flujo es:

```
  LECTOR FX ZEBRA  ──POST + token──▶  /api/v1/wms/etiquetas-rfid/scans/receive/  ──▶ DB: RfidScan (empresa del lector)
                                                                                         │
  NEXT.JS  ──poll GET cada 2s──▶  /api/v1/wms/etiquetas-rfid/scans/  ◀─────────────────┘
                                  (match auto con detalle)
```

**Importante arquitectura**:

- `POST /api/v1/wms/etiquetas-rfid/scans/receive/` es SOLO para el FX. **Next.js NUNCA llama a receive**.
  - Autenticación: token del `LectorRFID` (alta en WMS → RFID → Lectores RFID, ver "WMS - Lectores RFID"; el token se genera solo).
  - El token va en header `X-RFID-Token: <token>`, query `?token=<token>`, `Authorization: Bearer <token>` o `Authorization: Basic base64(<usuario>:<token>)` (contraseña = token, usuario libre). El HTTP POST del IoT Connector de Zebra solo ofrece Basic o TLS: con Basic se configura sin tocar la URL.
  - Acepta un evento suelto (`{"data": {"idHex": …}, "type": "SIMPLE"}`), un arreglo de eventos (lote) o NDJSON. Solo guarda EPCs en hex; heartbeats y eventos de gestión se ignoran.
  - Sin token válido o lector inactivo → `401`.
  - Cada lectura queda ligada a la empresa y al lector.
- Next.js solo consume 3 endpoints del V1 (mismo Bearer token que el resto del ERP). Todos acotados a la empresa activa del usuario, superusuario incluido (EC-884); sin empresa activa no se ve ni se borra nada. Las lecturas sin empresa (tags ajenos de `/api/receive-scan/` sin token) no aparecen en ninguno:
  1. `GET /api/v1/wms/etiquetas-rfid/scans/` → polling (últimas 50 lecturas de la empresa + MATCH; `?lector=<id>` para un solo lector)
  2. `GET /api/v1/wms/etiquetas-rfid/scanner-stats/` → debug (solo superusuario / admin de empresa)
  3. `POST /api/v1/wms/etiquetas-rfid/scans/clear/` → borra las lecturas de la empresa (solo superusuario / admin de empresa)

---

### 0) Onboarding SCANNER (1 modal simple)

No hay endpoint especial tipo onboarding. El modal consta de 3 partes:

| UI Element                                 | Código a ejecutar                                                        |
| ------------------------------------------ | ------------------------------------------------------------------------ |
| Botón **🔄 Iniciar Monitoreo** cada 2s     | `setInterval()` llamando `GET /api/v1/wms/etiquetas-rfid/scans/`         |
| Botón **🗑️ Purge List** (antes de empezar) | `POST /api/v1/wms/etiquetas-rfid/scans/clear/`                           |
| Botón **🛠️ Ver Status FX** (debug 1-clic)  | `GET /api/v1/wms/etiquetas-rfid/scanner-stats/?epc=<EPC_RECIEN_IMPRESO>` |

---

### 1) Polling de Lecturas (principal / polling cada 2s)

- **Endpoint**: `GET /api/v1/wms/etiquetas-rfid/scans/`
- **Descripción**: devuelve **últimas 50 filas de `RfidScan`** en orden DESC (reciente → antiguo); con `despues_de_id`, ascendente por `id` (ver abajo). **Cada scan trae su `match_impresion`** (true/false): la lectura se liga a su `EtiquetaRFIDDetalle` (misma empresa del lector) al recibirse en `scans/receive/`, o al registrar la impresión si la lectura llegó antes. La primera lectura pone la etiqueta en `LEIDO`. Los tags ajenos (p. ej. `3035…` de fábrica) salen con `match_impresion: false`. Un no admin solo ve el detalle de etiquetas de sus sucursales.
- **Autenticación**: Bearer token.
- **Query params (opcionales)**:
  - `solo_match=1`: solo lecturas de etiquetas impresas por el ERP.
  - `unicos=1`: la última lectura de cada EPC (el FX repite el mismo tag cada pocos segundos); sin `lector`, entre los lectores que el usuario puede ver (un no admin, los de sus sucursales; EC-984).
  - `limite=N`: máximo de lecturas (1-200, default 50).
  - `despues_de_id=N` (EC-982): cursor, solo lecturas con `id` mayor que `N` (entero ≥ 0; inválido → `400 {"despues_de_id"}`). Con `unicos=1`, la última lectura de cada EPC (por lector, de `RfidLecturaUltima`) sale solo si es posterior al cursor; se combina con `lector` y `solo_match`. **Con cursor el orden es por `id` ascendente** (lo más viejo primero, EC-984) y `limite` toma las primeras: si entre dos pollings llegan más de `limite` lecturas (una tarima frente a la antena), la respuesta trae las más viejas y el siguiente polling, con el `id` más alto devuelto como cursor, recoge las demás; con `unicos`, igual por el `id` de la última lectura de cada EPC (con cursor, la última por `id`, entre los lectores visibles para el usuario). **Límite del cursor por `id`**: puede perder una lectura que se liga más tarde a su etiqueta (`ligar_lecturas_previas`, registro tardío de la impresión; afecta a `solo_match`). Las lecturas de una empresa ya no se confirman fuera de orden de `id`: `scans/receive/` toma un candado por empresa antes de insertar y lo suelta al confirmar, así dos lectores simultáneos se forman unos ms y el lote con `id` menor siempre se confirma primero (#1468). Sin cursor, lo más nuevo primero, como siempre. Para ignorar lo leído antes de empezar una captura: al iniciarla toma el **`cursor`** de la respuesta (ver abajo) y en cada polling manda como `despues_de_id` el `cursor` de la respuesta anterior. (Tomar el `id` más alto de `scans`, o `0` si viene vacío, dejaba entrar lecturas viejas que se ligan después a una etiqueta cuando el feed venía vacío o filtrado por `solo_match`.) `receive` descarta la misma etiqueta del mismo lector durante 30 s, así que una pieza que ya estaba frente a la antena antes de empezar puede tardar hasta 30 s en reaparecer. Sin el parámetro, la misma respuesta de siempre.
  - Respuesta `cursor` (EC-998, entero, junto a `scans` y `debug_get`, que no cambian): sin `despues_de_id`, el `id` más alto de **todas** las lecturas visibles para el usuario (mismo alcance que `scans`, con el filtro de `lector`, sin `solo_match` ni `unicos`; `0` si no hay ninguna). Se fija **antes** de leer `scans`, así una lectura que llegue en medio sale en el siguiente polling. Cuesta una consulta más para admin y superusuario y hasta tres para un no admin (sus lectores, y las ramas con y sin lector por el índice `(lector, id)`), unos ms aunque no vea ninguna lectura. Con `despues_de_id`, el `id` más alto devuelto o, si no vino nada, el mismo `despues_de_id` (sin consultas extra).
  - `epc=XXXX` (hex, debug): busca directo este EPC en el payload y devuelve `debug_get.query_epc_search.found_in_scans` (booleano rápido sin iterar).

**Ejemplo URL de debug (recién impresa una etiqueta)**:

```
GET /api/v1/wms/etiquetas-rfid/scans/?epc=000012E32827000147C0C5F5
```

**Respuesta shape (mínimo a renderizar)**:

```json
{
  "cursor": 3856,
  "scans": [
    {
      "id": 3856,
      "epc": "000012E32827000147C0C5F5",
      "timestamp": "2026-08-07T19:51:45.490950+00:00",
      "antenna": 1,
      "rssi": -45.0,
      "reader_ip": "187.188.149.179",

      "match_impresion": true,

      "impresion_folio": "LAB-000022",
      "impresion_id": 22,
      "producto_nombre": "CAMISA MANGA LARGA RAYAS THAI PREMIUM VINO",
      "sku": "1000503G",
      "color": "VINO",
      "talla": "G",
      "barcode_value": "1000503G",
      "serial": "0001",
      "estado": "LEIDO",
      "detalle_id": 62,
      "match_debug": {
        "scan_epc": "000012E32827000147C0C5F5",
        "detalle_epc_raw": "000012E32827000147C0C5F5"
      }
    },

    {
      "id": 3827,
      "epc": "3035C9D34C5767C0004CCC4C",
      "timestamp": "...",
      "antenna": null,
      "rssi": null,
      "reader_ip": "187.188.149.179",
      "match_impresion": false,
      "match_debug": {
        "scan_epc": "3035C9D34C5767C0004CCC4C",
        "detalle_epc_raw": null
      }
    }
  ],

  "debug_get": {
    "scans_returned": 2,
    "scans_ligados": 1,
    "unique_epc_in_50_scans_count": 2,
    "unique_epc_prefixes_head30": ["0000", "3035"],
    "query_epc_search": {
      "query_epc": "000012E32827000147C0C5F5",
      "found_in_scans": true,
      "hit_variant": "000012E32827000147C0C5F5"
    }
  }
}
```

**Reglas de render UI**:

- Si `match_impresion === true` → fila en VERDE, muestra sku, color, talla, folio LAB-000XX.
- Si `match_impresion === false` → fila en ROJO / GRIS, muestra EPC en hex crudo.
- Usa `antenna` (int 1..8) y `rssi` (dBm, valor negativo: -30 bueno / -70 muy débil) como métricas de señal.
- `timestamp`: ISO string; mostrar hora local.

---

### 2) Ejemplo Next.js: Componente mínimo Scanner (copy-paste funcional)

```tsx
// app/wms/rfid-scanner/page.tsx
"use client";

import { useEffect, useMemo, useRef, useState } from "react";

type RfidScan = {
  id: number;
  epc: string;
  timestamp: string;
  antenna: number | null;
  rssi: number | null;
  reader_ip: string | null;
  match_impresion: boolean;
  impresion_folio?: string | null;
  sku?: string | null;
  color?: string | null;
  talla?: string | null;
  producto_nombre?: string | null;
  barcode_value?: string | null;
  serial?: string | null;
  detalle_id?: number | null;
  match_debug?: Record<string, unknown>;
};

const BASE = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8003";

function authHeaders(token: string): Record<string, string> {
  return {
    Authorization: `Bearer ${token}`,
    "Content-Type": "application/json",
  };
}

export default function RfidScannerPage() {
  const token = "tu-token-jwt"; // reemplaza: getToken() de tu sesión
  const [running, setRunning] = useState(false);
  const [scans, setScans] = useState<RfidScan[]>([]);
  const lastSeenId = useRef(0);
  const timer = useRef<ReturnType<typeof setInterval> | null>(null);

  const uniqueByEpc = useMemo(() => {
    const seen = new Map<string, RfidScan>();
    for (const s of [...scans].sort((a, b) => b.id - a.id)) seen.set(s.epc, s);
    return Array.from(seen.values());
  }, [scans]);

  async function fetchOnce() {
    const res = await fetch(`${BASE}/api/v1/wms/etiquetas-rfid/scans/`, {
      headers: authHeaders(token),
    });
    const json = await res.json();
    const list: RfidScan[] = json.scans ?? [];
    const nuevos = list.filter((s) => s.id > lastSeenId.current);
    if (nuevos.length > 0) {
      setScans((prev) => [...nuevos, ...prev].slice(0, 200));
      lastSeenId.current = Math.max(
        lastSeenId.current,
        ...nuevos.map((s) => s.id),
      );
    }
  }

  async function purgeList() {
    await fetch(`${BASE}/api/v1/wms/etiquetas-rfid/scans/clear/`, {
      method: "POST",
      headers: authHeaders(token),
    });
    lastSeenId.current = 0;
    setScans([]);
  }

  function toggle() {
    setRunning((prev) => {
      const next = !prev;
      if (next) {
        timer.current = setInterval(fetchOnce, 2000);
        fetchOnce();
      } else if (timer.current) {
        clearInterval(timer.current);
        timer.current = null;
      }
      return next;
    });
  }

  useEffect(
    () => () => {
      if (timer.current) clearInterval(timer.current);
    },
    [],
  );

  return (
    <main className="p-6 max-w-6xl mx-auto space-y-4">
      <div className="flex gap-3">
        <button
          onClick={toggle}
          className="px-4 py-2 rounded bg-blue-600 text-white"
        >
          {running ? "Detener Monitoreo" : "Iniciar Monitoreo (2s)"}
        </button>
        <button
          onClick={purgeList}
          className="px-4 py-2 rounded bg-red-500 text-white"
        >
          Purge List
        </button>
      </div>

      <div className="text-sm text-gray-600">
        Últimas lecturas: {scans.length} rows · Únicas por EPC:{" "}
        {uniqueByEpc.length}
      </div>

      <table className="w-full text-sm border">
        <thead>
          <tr className="bg-gray-100">
            <th className="px-3 py-2 text-left">ID</th>
            <th className="px-3 py-2 text-left">MATCH</th>
            <th className="px-3 py-2 text-left">EPC</th>
            <th className="px-3 py-2 text-left">SKU · Color · Talla</th>
            <th className="px-3 py-2 text-left">Folio</th>
            <th className="px-3 py-2 text-left">ANT</th>
            <th className="px-3 py-2 text-left">RSSI</th>
            <th className="px-3 py-2 text-left">Timestamp</th>
          </tr>
        </thead>
        <tbody>
          {uniqueByEpc.map((s) => (
            <tr
              key={s.id}
              className={s.match_impresion ? "bg-green-50" : "bg-red-50"}
            >
              <td className="px-3 py-2">{s.id}</td>
              <td className="px-3 py-2 font-semibold">
                {s.match_impresion ? "✅ SI" : "❌ NO"}
              </td>
              <td className="px-3 py-2 font-mono text-xs">{s.epc}</td>
              <td className="px-3 py-2">
                {s.match_impresion
                  ? `${s.sku} · ${s.color ?? ""} · ${s.talla ?? ""}`
                  : "—"}
              </td>
              <td className="px-3 py-2">{s.impresion_folio ?? "—"}</td>
              <td className="px-3 py-2">{s.antenna ?? "—"}</td>
              <td className="px-3 py-2">{s.rssi ?? "—"}</td>
              <td className="px-3 py-2">
                {new Date(s.timestamp).toLocaleString()}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </main>
  );
}
```

---

### 3) Endpoint Debug Status FX (1 clic, sin entrar Vercel)

Útil para:

- Saber **cuándo fue la última lectura del FX** (`last_scan_seconds_ago`: si es `> 300` = FX está apagado / no conectado a internet).
- Buscar **rápido si una etiqueta recién impresa fue leída** por el FX sin abrir el admin Django.

- **Endpoint**: `GET /api/v1/wms/etiquetas-rfid/scanner-stats/`
- **Query params**:
  - `epc=XXXX` (opcional): EPC hex de una etiqueta recién impresa para buscarlo directo en la DB.

**Ejemplo**:

```
GET /api/v1/wms/etiquetas-rfid/scanner-stats/?epc=000012E32827000147C0C5F5
```

**Respuesta shape**:

```json
{
  "status": "ok",
  "total_rfidscan_rows": 1,
  "last_scan_ts": "2026-08-07T19:51:45.490950+00:00",
  "last_scan_seconds_ago": 26,
  "last_5_scans": [
    {
      "id": 3856,
      "epc": "000012e32827000147c0c5f5",
      "epc_len": 24,
      "antenna": 1,
      "rssi": -45,
      "reader_ip": "187.188.149.179",
      "ts": "..."
    }
  ],
  "query_epc": "000012e32827000147c0c5f5",
  "query_epc_found_count": 1,
  "query_epc_found_samples": [
    {
      "id": 3856,
      "epc": "...",
      "epc_len": 24,
      "antenna": 1,
      "rssi": -45,
      "ts": "..."
    }
  ],
  "receive_endpoint_info": {
    "fx_post_url_required": "POST https://TU-BACKEND/api/v1/wms/etiquetas-rfid/scans/receive/ (el FX llama aquí, NO Next.js)",
    "method_required": "POST con token del LectorRFID (header X-RFID-Token o ?token=). Next.js NO usa receive/",
    "note": "Next.js solo consume scans/ (polling), scans/clear (purge) y scanner-stats (debug)."
  }
}
```

---

### 4) Purge List (vaciar lecturas antes de una prueba)

- **Endpoint**: `POST /api/v1/wms/etiquetas-rfid/scans/clear/`
- **Body** (opcional, #1455): `{"lector": 9, "hasta_id": 96458}`. `lector` borra solo las de ese lector; `hasta_id` solo las de `id <= N` (lo leído antes de empezar una captura). No numérico → `400`. Sin filtros: todo lo de la empresa (mantenimiento). Para ignorar lecturas previas sin borrar nada, las pantallas de captura deben preferir `?despues_de_id=` del feed.
- **Alcance**: solo superusuario o admin de empresa (otro usuario → `403`). Borra las lecturas de la empresa activa, todas sus sucursales; el superusuario no borra las de otras empresas (EC-884). Sin empresa activa → `deleted: 0`.
- **Respuesta**:
  ```json
  { "status": "success", "deleted": 42, "filtros": {"lector": null, "hasta_id": null} }
  ```

---

### 5) Checklist Integración Scanner Next.js

| Paso | Acción                                                                                                                                                                                                         |
| ---- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1    | Da de alta el lector en admin (*Lectores RFID*) y configura en el FX su **POST URL**: `https://TU-BACKEND/api/v1/wms/etiquetas-rfid/scans/receive/` con autenticación **Basic** (usuario libre, contraseña = token) o, si el firmware no la ofrece, `?token=<token>` en la URL. |
| 2    | (Antes de empezar) Click **Purge List** = `POST /api/v1/wms/etiquetas-rfid/scans/clear/`.                                                                                                                      |
| 3    | Click **Iniciar Monitoreo** = `setInterval` cada **2000 ms (2s)** llamando `GET /api/v1/wms/etiquetas-rfid/scans/`. Usa `lastSeenId` (Ref) para agregar solo scans nuevos (ids mayores).                       |
| 4    | Render tabla: columna `MATCH=✅/❌` + `sku`, `color`, `talla`, `folio`, `antenna`, `rssi`, `timestamp`. Si `match_impresion=false` mostrar EPC hex crudo; si `true` pintar fila VERDE con los campos producto. |
| 5    | Debug rápido: ante duda click **Status FX** = `GET /scanner-stats/?epc=<EPC_IMPRESO>` y revisa `query_epc_found_count` (0 no leída, ≥1 leída) + `last_scan_seconds_ago` (>300s = FX offline).                  |

---

## 📡 WMS - Lectores RFID (administración)

Pantalla **WMS → RFID → Lectores RFID**. Alta, lista y baja de los lectores FX de la empresa activa, cada uno con su token. Ya no hace falta el admin de Django para dar de alta un lector.

- **Ruta**: `/api/v1/wms/etiquetas-rfid/lectores/` (mismo prefijo que el resto del RFID).
- **Alcance**: siempre la empresa activa del usuario, superusuario incluido (como `scans/` y `scanner-stats`). Un usuario que no es admin solo ve los lectores de sus sucursales. Un lector de otra empresa responde `404`.
- **Permisos**: para leer, `R-WMS-SCANNER`; sin él, `403`. Solo el superusuario o el admin de empresa (`is_admin_empresa`) puede crear o eliminar; para los demás, `403`.

### Listar

`GET /api/v1/wms/etiquetas-rfid/lectores/`. Sin `?limit=` regresa un arreglo; con `?limit=&offset=` regresa `{count, next, previous, results}`.

```json
[
  {
    "id": 9,
    "nombre": "fx-toneles",
    "ubicacion": "",
    "sucursal": 1,
    "sucursal_nombre": "Toneles",
    "url_fx": "https://nucleo-erp.vercel.app/api/receive-scan/?token=••••WZXk",
    "estado": "SIN_CONEXION",
    "ultima_conexion": "2026-11-23T14:04:23.497935-06:00",
    "ultima_lectura": "2026-11-23T13:25:13.669896-06:00",
    "created_at": "2026-11-05T12:40:19.248597-06:00"
  }
]
```

- `url_fx` es la URL completa que se pega en el **IoT Connector** del FX (HTTP POST). En el `GET` va con el token enmascarado (`••••` + últimos 4); completa solo al crear o regenerar. Lleva la base del servidor que atendió la petición: en local, `http://localhost:8003/...`; en producción, `https://nucleo-erp.vercel.app/...`.
- `estado` sale de las dos marcas del lector, con una ventana de 300 s:
  - `LEYENDO`: entraron tags en esa ventana.
  - `CONECTADO_SIN_TAGS`: el FX sí se reportó, pero sin tags.
  - `SIN_CONEXION`: el FX nunca se ha reportado, o no se reporta desde hace más de 300 s.
- `ultima_conexion` es el último POST autenticado del FX, traiga tags o no. `ultima_lectura` es el último POST que trajo tags. Las dos van en ISO; son `null` si nunca ha pasado.
- **Costo**: una consulta para la página completa, más el `count` si se pagina, y una más para las sucursales si el usuario no es admin. No crece con el número de lectores.

`GET /lectores/{id}/` regresa el mismo objeto de un solo lector.

### Crear

`POST /api/v1/wms/etiquetas-rfid/lectores/`

```json
{ "nombre": "FX Andén 2", "ubicacion": "Puerta 2", "sucursal": 1 }
```

- `nombre` es obligatorio. Debe ser único entre los lectores vigentes de la empresa, sin distinguir mayúsculas. Si se repite: `400 {"nombre": ["Ya existe un lector con este nombre en la empresa."]}`.
- `ubicacion` es opcional, texto libre.
- `sucursal` es opcional. Si no viene, se usa la sucursal por defecto del usuario; debe ser de la empresa activa, si no responde `400 {"sucursal": [...]}`. La sucursal decide quién ve las lecturas del lector.
- Un usuario sin empresa activa recibe `400`.
- **Respuesta**: `201` con el lector completo, `url_fx` incluida. El token se genera al crear el lector; esta respuesta es la única que trae `url_fx` completa (para otra, `regenerar-token`).

### Eliminar

`DELETE /api/v1/wms/etiquetas-rfid/lectores/{id}/` responde `204`.

- Es un **soft delete** (`activo = false`): las lecturas que ya registró el lector se conservan.
- Su token deja de funcionar de inmediato: `/api/receive-scan/` y `scans/receive/` responden `401`.
- El lector ya no aparece en el `GET`, y su detalle responde `404`.
- Su nombre queda libre para un lector nuevo.

### Cambio en `/api/receive-scan/`

- **Con token** (`?token=`, `X-RFID-Token`, Bearer o Basic): la lectura queda ligada a su lector. Si el token no es de ningún lector activo (porque se eliminó o porque es inventado), responde `401` y ya no se guarda como lectura sin token.
- **Sin token**: `401` (ver "Seguridad y escala de lectores RFID").

El lector de hoy, en `192.168.1.249`, ya estaba registrado como `fx-toneles` con su propio token. Sigue funcionando sin reconfigurar el FX.

### Escaneo por lector

**Lecturas de un lector.** `GET /api/v1/wms/etiquetas-rfid/scans/?lector=<id>` regresa solo las lecturas de ese lector. Se combina con `unicos=1` y `solo_match=1`.

- Sin `lector`, regresa todas las de la empresa, igual que antes.
- Un `lector` que no es número responde `400 {"lector": ...}`.
- Cada scan trae ahora `lector_id` y `lector_nombre`. Los dos son `null` en lecturas sin token.
- Sigue costando una sola consulta.

**Qué lector registra una lectura.** La lectura queda en el lector **dueño del token** que manda el FX. Para que las lecturas caigan en otro lector, hay que pegar el `url_fx` de ese lector en el IoT Connector del FX.

**Aviso "en uso".** Es informativo: no bloquea a nadie.

- `POST /api/v1/wms/etiquetas-rfid/lectores/{id}/en-uso/` con `{ "pantalla": "Recepcion", "documento": "REC-123" }`.
  - Los dos campos son opcionales: `pantalla` acepta hasta 50 caracteres y `documento` hasta 100.
  - El front lo manda cada 30 s mientras alguien escanea con ese lector.
  - Lo puede llamar cualquiera con `R-WMS-SCANNER`.
  - Responde `200 {"en_uso_por": {...}}`.
- `GET lectores/` trae en cada lector `en_uso_por: { usuario, pantalla, documento, desde } | null`.
  - `usuario` es el nombre visible: nombre completo o, si no tiene, su correo.
  - `desde` se conserva mientras el mismo usuario siga en la misma pantalla y documento.
  - Si pasan **60 s sin latido**, regresa `null`.
  - Si otro usuario manda latido sobre el mismo lector, queda como el usuario en uso.
  - No agrega consultas al listado.

`scanner-stats.lectores[]` ya usa los mismos `id` del catálogo de lectores.

### Seguridad y escala de lectores RFID

**Token.**

- En la base solo se guarda el SHA-256 del token y sus últimos 4 caracteres.
- `url_fx` va completa una sola vez: en la respuesta del `POST` que crea el lector y en `POST lectores/{id}/regenerar-token/`. Regenerar es solo para admin, y el token anterior deja de valer de inmediato.
- En el `GET`, para todos los usuarios, `url_fx` va enmascarada: `...?token=••••WZXk`.
- Los lectores que ya existían conservan su token: el FX no se reconfigura.

**`/api/receive-scan/` y `scans/receive/`.**

- Sin token, o con un token inventado o de un lector eliminado: `401`. Ya no existe el modo sin token.
- El token se puede mandar en `?token=`, en el header `X-RFID-Token`, con Bearer o con Basic (contraseña = token). Lo recomendable es Basic o el header, para que el token no quede en los logs de Vercel ni de proxies, que guardan la URL completa.
- **Rate limit:** 600 peticiones por minuto por token; arriba de eso, `429`. Se lleva en la base, en el mismo `UPDATE` del heartbeat, así que vale igual entre instancias de Vercel.
- **Tamaño:** más de 1 MB o más de 2000 lecturas en una petición → `413`.
- **Validación:**
  - El EPC debe ser hexadecimal, de 8 a 64 caracteres; si no, se ignora.
  - Una antena fuera de 0–64, o un RSSI fuera de −150 a 20 dBm, se guardan como `null`, pero la lectura se guarda.
  - La hora es siempre la del servidor: no se usa el timestamp del FX.
- **Deduplicación:** la misma etiqueta frente al mismo lector se guarda a lo más una vez cada 30 s.
- **Respuesta:** `{status, count, duplicadas}`, donde `duplicadas` son las lecturas omitidas por esa ventana. El detalle del parseo solo sale con `?debug=1`.

**Lecturas.**

- **Retención:** las lecturas de más de 30 días se borran solas, en lotes de 5000, a lo más una vez por hora. Las etiquetas conservan su estado `LEIDO` y su `leida_at`.
- **`scans/?unicos=1`:** sale de una tabla con la última lectura por lector y EPC. Su costo depende de cuántas etiquetas distintas hay, no del tamaño del historial.
- **`scans/?lector=<id>`** de otra empresa, o de una sucursal ajena: `404`.
- **`scanner-stats`:** `total_rfidscan_rows` cuenta hasta 10 000. Si hay más, regresa 10 000 con `total_es_tope: true`.

---

## 🤖 Asistente IA (Chat)

Asistente conversacional para ejecutar consultas y acciones controladas desde el frontend (próxima integración en Next.js).

- **Endpoint**: `POST /api/v1/ai/chat/`
- **Autenticación**: sesión/Token del usuario (hereda permisos).
- **Headers**: `Content-Type: application/json`

### Request

```json
{
  "message": "¿Cuántas empresas tengo?",
  "conversation": [
    { "role": "user", "content": "Hola" },
    { "role": "assistant", "content": "¿En qué te ayudo?" }
  ]
}
```

Notas:

- `message` es obligatorio.
- `conversation` es opcional; enviar historial breve mejora el contexto (máx. ~20 turnos recientes).
- **Importes (EC-784)**: la herramienta `get_last_cliente_compra` sigue la misma regla que el listado y el detalle de pedidos (contabilidad de ventas **o** de compras). Su resultado trae `"puede_ver_importes": true|false`; sin permiso se omite `last_purchase.gran_total`, tanto en lo que recibe el modelo como en `tool_results`. La última compra se elige por fecha (`-created_at`), no por monto.
- **Qué cuenta como compra (EC-830)**: solo ventas reales, la misma regla que `fecha_ultima_compra` de `GET /terceros/clientes/` (`ventas.scope.pedidos_venta_real`): pedidos activos que no sean MUESTRA ni PEDIDO DE ERROR ni estén en BORRADOR, POR AUTORIZAR o CANCELADO. Sin ninguna, `last_purchase` es `null`.

### Response

```json
{
  "reply": "Tienes 1 empresa.",
  "tool_results": [
    {
      "name": "count_empresas",
      "args": {},
      "result": { "ok": true, "count": 1 }
    }
  ]
}
```

---

## 🔔 N. Sistema de Notificaciones

**Base URL**: `/api/v1/notificaciones/`
**Autenticación**: `Authorization: Bearer <TOKEN>`
**Content-Type**: `application/json`

### Quick Start (4 endpoints)

| Método | Ruta                                                | Para qué                                                                                   |
| ------ | --------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| `GET`  | `/api/v1/notificaciones/sin-leer/count/`            | Badge rojo (contador ligero). Respuesta: `{count, ultima_notificacion_id}`                 |
| `GET`  | `/api/v1/notificaciones/`                           | Dropdown lista — soporta `?leido=false&modulo=ventas&limit=20&offset=0`. Sin `limit` regresa un arreglo plano; con `limit` regresa `{count, next, previous, results}` (tope 500; `limit`/`offset` inválidos → `400`, #950). `?search=` busca en título y mensaje (#1346); `?ordering=` (`id`, `titulo`, `mensaje`, `modulo`, `tipo`, `leido`, `leido_at`, `data`, `created_at`) desempata por `id` (#1345); sin él, `-created_at` |
| `POST` | `/api/v1/notificaciones/{id}/marcar-leida/`         | Marcar 1 notificación como leída                                                           |
| `POST` | `/api/v1/notificaciones/marcar-todas-leidas/`       | Marcar TODO como leído                                                                     |

> 💡 Para la campana, consultar `sin-leer/count/` cada cierto tiempo (el front lo hace cada 60 s) y recargar la lista cuando cambie `ultima_notificacion_id`. `stream/` (SSE) se eliminó (#1315): pedía el JWT en la URL y ocupaba la función y la BD ~6 min por conexión.

---

### Notificaciones al vendedor: cotización autorizada / rechazada

Cuando Mesa de Control **autoriza** (`POST /api/v1/ventas/cotizaciones/{id}/autorizar/`) o **rechaza** (`.../rechazar/`, con `comentario` obligatorio; el motivo viaja en el mensaje y en `data.motivo`) una cotización, el **vendedor de la cotización** recibe una `Notificacion` (un solo INSERT dentro de la misma transacción; aparece en el contador y en el listado). Se filtra con `?modulo=ventas`. No hay endpoint nuevo.

| `tipo` | `titulo` | `mensaje` (ejemplo) | `data` |
| --- | --- | --- | --- |
| `cotizacion_autorizada` | Cotización autorizada | Tu cotización #123 fue autorizada y generó el pedido P-000045. | `{cotizacion_id, pedido_id, pedido_folio}` |
| `cotizacion_rechazada` | Cotización rechazada | Tu cotización #123 fue rechazada: <motivo> | `{cotizacion_id, motivo}` |

### Recordatorios del CRM (EC-1133)

Al llegar la fecha, el **dueño de la oportunidad** (`Oportunidad.vendedor`; sin vendedor, el autor del seguimiento) recibe una `Notificacion` en su campana, con `modulo: "ventas"`:

- por cada **seguimiento** pendiente cuya `fecha_recordatorio` ya llegó (`ventas/oportunidad-seguimientos/`), y
- por el **`proximo_contacto`** de cada oportunidad.

No avisan: seguimientos completados, oportunidades Perdidas o dadas de baja, y las de otra empresa que no sea la activa. Cada fecha se avisa **una sola vez**. Si el vendedor cambia la fecha, se vuelve a avisar cuando llegue la nueva. Lo vencido (fecha pasada sin avisar) llega una vez, marcado `vencido: true`.

| `tipo` | `titulo` (ejemplo) | `mensaje` (ejemplo) | `data` |
| --- | --- | --- | --- |
| `crm_recordatorio` | Recordatorio: Llamada · Uniformes | Para hoy. Llamar por la muestra | `{origen: "seguimiento", oportunidad_id, seguimiento_id, tipo_seguimiento, fecha, vencido}` |
| `crm_recordatorio` | Próximo contacto · Uniformes | Vencido desde el 15/12/2026. Contacta a Uniformes (Laura). | `{origen: "oportunidad", oportunidad_id, seguimiento_id: null, tipo_seguimiento: null, fecha, vencido}` |
| `crm_recordatorios` | Tienes 14 recordatorios del CRM | 2 para hoy y 12 vencidos. Revísalos en tu agenda. | `{origen: "resumen", total, vencidos, seguimiento_ids, oportunidad_ids}` |

- Si en una misma revisión hay más de 10 avisos (p. ej. lo vencido del primer día), llega uno solo de resumen (`crm_recordatorios`).
- **Sin cron.** Se generan cuando el usuario consulta la campana (`sin-leer/count/` o la lista), a lo más una vez por minuto por usuario. Sin nada pendiente, eso cuesta una consulta (dos `EXISTS` con índice); el resto del minuto, ninguna. El front no necesita llamar nada nuevo: el sondeo de 60 s del contador ya los trae.

Sugerencia para el frontend: navegar con `data.pedido_id` / `data.cotizacion_id`.

---

### Ejemplos copiar/pegar (TypeScript / fetch)

```ts
// 1) Contador sin leer (badge)
export async function notificacionesCount(token: string) {
  const res = await fetch(
    "http://localhost:8003/api/v1/notificaciones/sin-leer/count/",
    { headers: { Authorization: `Bearer ${token}` } },
  );
  return (await res.json()) as { count: number };
}

// 2) Lista las 20 más recientes (sin leer)
export async function notificacionesLista(token: string, soloSinLeer = true) {
  const params = new URLSearchParams({
    leido: soloSinLeer ? "false" : "true",
    page: "1",
    page_size: "20",
  });
  const res = await fetch(
    `http://localhost:8003/api/v1/notificaciones/?${params}`,
    { headers: { Authorization: `Bearer ${token}` } },
  );
  return (await res.json()) as {
    count: number;
    next: string | null;
    results: Notificacion[];
  };
}

// 3) Marcar UNA como leída (onclick notificación)
export async function notificacionMarcarLeida(id: number, token: string) {
  const res = await fetch(
    `http://localhost:8003/api/v1/notificaciones/${id}/marcar-leida/`,
    {
      method: "POST",
      headers: { Authorization: `Bearer ${token}` },
    },
  );
  return (await res.json()) as Notificacion;
}
```

---

### Tipos TypeScript

```ts
export interface Notificacion {
  id: number;
  titulo: string;
  mensaje: string;
  modulo: string; // "ventas", "compras", etc.
  tipo: string; // ej: "cotizacion_en_revision"
  leido: boolean;
  leido_at: string | null; // ISO 8601
  data: {
    cotizacion_id?: number;
    vendedor_id?: number | null;
    vendedor_nombre?: string;
    cliente_nombre?: string | null;
    gran_total?: number;
    enviada_en?: string; // ISO 8601
    [k: string]: any;
  } | null;
  created_at: string; // ISO 8601
}
```

---

### Navegación onclick

```ts
// Cuando el usuario da click en una notificación:
if (n.tipo === "cotizacion_en_revision" && n.data?.cotizacion_id) {
  router.push(`/ventas/cotizaciones/${n.data.cotizacion_id}`);
  await notificacionMarcarLeida(n.id, token);
}
```

---

### Tipos emitidos hoy

| `tipo`                   | `modulo` | Trigger                                                                                                                                               |
| ------------------------ | -------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| `cotizacion_en_revision` | `ventas` | Vendedor llama `POST /ventas/cotizaciones/{id}/enviar-revision/` → usuarios con Rol `MESA-DE-CONTROL` de la misma empresa reciben 1 notificación c/u. |

### Consultas soportadas

- Conteos: “¿Cuántas empresas/usuarios/cotizaciones hay?”
- Listados: “Lista las 5 empresas”, “Muéstrame 10 usuarios de mi empresa”
- Búsquedas: “Busca clientes con RFC XAXX010101000”
- Detalles: “Dame los datos de la empresa lazzar-mex-0001”
- Permisos: “¿Qué permisos efectivos tengo?”

### Acciones (crear)

- Empresa (solo superuser): “Crea una empresa …”
- Rol (solo superuser): “Crea un rol Ventas …”
- Usuario (admin-empresa o superuser): “Crea un usuario maria.garcia con rol Ventas …”
- Cliente (admin-empresa o superuser): “Crea un cliente ‘Comercial XYZ’ con RFC XAXX010101000”

El asistente valida campos críticos (RFC, SAT) y solicitará datos faltantes.

### Seguridad

- Respeta permisos del usuario autenticado:
  - Superuser: puede crear Empresas y Roles; también Usuarios y Clientes.
  - Admin de empresa: puede crear Usuarios y Clientes en su empresa.
  - Usuario normal: consultas; no crea.
- Si faltan permisos o datos, el asistente lo indicará sin ejecutar acciones.

### Notas de configuración

- Variables de entorno:
  - `OPENAI_API_KEY` (obligatoria)
  - `OPENAI_MODEL` (opcional, por defecto `gpt-4o-mini`)
  - `OPENAI_BASE_URL` (opcional)
- Archivos relevantes:
  - Endpoint DRF: `ia/api/urls.py`, `ia/api/views.py`
  - Configuración: `ERP/settings.py`

---

## 👥 12. Recursos Humanos (RH)

**Base URL**: `/api/v1/hr/`

**Autenticación**: Bearer Token obligatorio en todos los endpoints.

**Permisos** (EC-1150; nóminas desde #401). Sin el código → `403`, también en el detalle de un registro que no existe. Superusuario y admin de empresa pasan siempre.

| Código | Permite |
|---|---|
| `R-RH` | Consultar: listados, detalles, `empleados/selector/`, `puestos/selector/` y `dashboard/` |
| `E-RH` | Crear y editar, el checador (`registrar_entrada/`, `registrar_salida/`), `calcular_totales/` y `generar_periodo/` |
| `D-RH` | Borrar, y `aprobar/` y `rechazar/` de vacaciones y permisos/ausencias (#1319) |

Estos cambios van en una edición (`PUT`/`PATCH`) o un alta normales pero exigen `D-RH`; sin él → `403` y no se guarda nada de la petición. En una edición basta `D-RH` si sólo cambia eso; si cambia además otro campo, o en un alta, también hace falta `E-RH`:

- Empleado, puesto, área, contrato, turno e incidencia: darlos de baja (`activo` de `true` a `false`), igual que con `DELETE`.
- Empleado e incidencia: reactivarlos (`activo` de `false` a `true`). En los demás basta `E-RH`.
- Asistencia: justificarla (`estado` de otro valor a `justificada`, o crearla ya `justificada`) y quitar la justificación (`estado` de `justificada` a otro valor).
- Productividad: devolverla a borrador (`estado` de `confirmado` a `borrador`).
- Nómina: pagarla (con su `fecha_pago`) o cancelarla.

Y estas ediciones exigen los dos, `E-RH` y `D-RH`:

- Empleado activo: poner una `fecha_baja` de hoy o anterior, que lo saca de `generar_periodo/`. Una futura (baja programada) sólo pide `E-RH`.
- Asistencia `justificada`: cambiarle `empleado` o `fecha`.
- Productividad `confirmado`: editarla sin devolverla a borrador.

Excepción: `registrar_entrada/` sobre una falta `justificada` la completa y le quita la justificación con sólo `E-RH` (2.1).

**Multi-tenant / Aislamiento por empresa**:

- Listados (GET /collection): sin `empresa` activa, `[]` vacío (superusuario) o `403` (los códigos se resuelven en la empresa activa).
- Detalle (GET /{id}/): registro de otra empresa responde `404 Not Found`.
- Creación/edición cross-empresa: `400 Bad Request` con detalle del campo que violenta la regla.
- Superusuario: igual que cualquier usuario, sólo su empresa activa (EC-798, #1314): lecturas, escrituras, `aprobar`/`rechazar`, `generar_periodo` y el dashboard. Sin empresa activa: listados `[]` y dashboard `403`.

**Delete = siempre soft-delete** (`activo=False`). Nada se borra físicamente. Si el registro tiene dependencias FK (PROTECT) responde `409 Conflict` con lista de las dependencias que lo bloquean.

**Búsqueda y filtros globales** (todos los endpoints `GET /collection/`):
| Feature | Uso |
|---|---|
| Filtro igualdad | `?campo=valor` |
| Rango fecha ≥ | `?fecha__gte=2025-09-01` |
| Rango fecha ≤ | `?fecha__lte=2025-09-30` |
| Búsqueda de texto | `?search=Juan Pérez` (campos por endpoint; cada palabra debe aparecer en alguno, sin distinguir mayúsculas). En los documentos de un empleado (contratos, asistencias, control de horas, vacaciones, permisos, incidencias, evaluaciones, capacitaciones, nóminas y productividad) incluye al **empleado**: `numero_empleado`, `nombre`, `apellido_paterno` y `apellido_materno`, los mismos campos del `q` de `empleados/selector/` (#1802) |
| Ordenamiento | `?ordering=fecha` ascendente / `?ordering=-fecha` descendente |
| Paginado | No hay: los listados de RH regresan el arreglo completo (`?page`/`page_size` no existen). Sólo `puestos/selector/` y `empleados/selector/` paginan, con `limit`/`offset` o `limit=all` (todo en una página) |

---

### 0) Catálogos base (Onboarding / Catálogos)

Usa estos endpoints para poblar los selects/dropdowns de los formularios de RH.

#### 0.1 Puestos

- **Listado**: `GET /api/v1/hr/puestos/`
  - **Query params (opcionales)**: `area`, `activo`, `empresa`
  - **Search**: `nombre`, `descripcion`
  - **Ordering**: `nombre`, `salario_base`, `creado_en`
- **Crear**: `POST /api/v1/hr/puestos/`
- **Detalle**: `GET /api/v1/hr/puestos/{id}/`
- **Editar**: `PUT / PATCH /api/v1/hr/puestos/{id}/`
- **Eliminar (soft)**: `DELETE /api/v1/hr/puestos/{id}/` → `activo=False`
- **Selector** (EC-1036): `GET /api/v1/hr/puestos/selector/` para dropdowns y filtros. Filas `{id, nombre, area, area_nombre, activo}` (sin `descripcion` ni `salario_base`; el salario se lee de `puestos/{id}/`), ordenadas por `nombre`. Mismos parámetros que `empleados/selector/` (abajo) salvo `sucursal`; `q` busca en `nombre`.

**Body — Crear / Editar**

```json
{
  "empresa": 1,
  "departamento": 3,
  "area": 5,
  "nombre": "Operador de Máquina",
  "descripcion": "Opera maquinaria de producción",
  "salario_base": "15000.00",
  "nivel_riesgo": "medio",
  "requisitos": "Preparatoria trunca, 1 año experiencia"
}
```

#### 0.2 Departamentos (usar `areas/`)

- **Listado**: `GET /api/v1/hr/areas/`
  - **Query params**: `departamento`, `activo`, `responsable`
  - **Search**: `nombre`, `codigo`, `descripcion`
  - **Ordering**: `nombre`, `codigo`
- **CRUD**: igual que puestos: `POST`, `GET /{id}/`, `PUT/PATCH /{id}/`, `DELETE /{id}/` (soft)

**Body — Crear Área**

```json
{
  "departamento": 3,
  "codigo": "PROD",
  "nombre": "Producción",
  "responsable": null,
  "descripcion": "Piso de planta"
}
```

#### 0.3 Turnos

- **Listado**: `GET /api/v1/hr/turnos/`
  - **Query params**: `activo`, `empresa`, `dias_laborales`
  - **Search**: `nombre`, `descripcion`
  - **Ordering**: `nombre`, `hora_entrada`, `hora_salida`, `horas_base_diarias`
- **CRUD**: estándar

**Body — Crear Turno**

```json
{
  "empresa": 1,
  "nombre": "Matutino",
  "hora_entrada": "08:00:00",
  "hora_salida": "16:30:00",
  "dias_laborales": ["L", "M", "X", "J", "V"],
  "horas_base_diarias": "8.00",
  "tolerancia_retardo_minutos": 5,
  "descripcion": "Turno de 8 horas con 30 min de comida"
}
```

**Validaciones**: `hora_salida > hora_entrada`, `horas_base_diarias` no puede exceder `hora_salida - hora_entrada`.

#### 0.4 Calendarios (feriados, descansos programados)

- **Listado**: `GET /api/v1/hr/calendarios/`
  - **Query params**: `turno`, `tipo`, `fecha__gte`, `fecha__lte`
  - **Search**: `tipo`, `turno__nombre`
  - **Ordering**: `fecha`, `tipo`
- **CRUD**: estándar

**Body**

```json
{
  "turno": 1,
  "fecha": "2025-12-25",
  "tipo": "feriado",
  "descripcion": "Navidad"
}
```

Valores `tipo`: `laboral`, `descanso`, `feriado`, `especial`.

---

### 1) Empleados (Expediente completo)

- **Listado**: `GET /api/v1/hr/empleados/`
  - **Query params**: `sucursal`, `departamento`, `puesto`, `turno`, `activo`, `sexo`, `estado_civil`
  - **Search**: `nombre`, `apellido_paterno`, `apellido_materno`, `numero_empleado`, `curp`, `rfc`, `email`, `telefono`, `nss`
  - **Ordering**: `numero_empleado`, `apellido_paterno`, `nombre`, `fecha_ingreso`, `fecha_nacimiento`
- **Crear**: `POST /api/v1/hr/empleados/`
- **Detalle**: `GET /api/v1/hr/empleados/{id}/`
- **Editar**: `PUT / PATCH /api/v1/hr/empleados/{id}/`
- **Eliminar (soft)**: `DELETE /api/v1/hr/empleados/{id}/` → `activo=False`
- **Selector** (EC-1036): `GET /api/v1/hr/empleados/selector/` para dropdowns y filtros, sin datos sensibles. Filas `{id, numero_empleado, nombre, apellido_paterno, apellido_materno, nombre_completo, activo, sucursal, departamento, puesto, turno}` (ids en las FK), ordenadas por `apellido_paterno`, `nombre`. Sólo la empresa activa (también la del superusuario); sin ella, vacío.
  - Siempre paginado `{count, next, previous, results}`: `limit` (50 por defecto, máx. 500) y `offset`.
  - `limit=all` (#1670, sin distinguir mayúsculas): el padrón completo que cumple los filtros (`q`, `ids`, `activo`, `sucursal`) en una sola página y una consulta: `{count, next: null, previous: null, results}` con `count` = filas. Tope de seguridad de 5,000 filas (#1933; el padrón era de 1,201 empleados al 2026-12): nunca recorta en silencio; con más filas responde `400 {"limit": ["Hay más de 5,000 filas: acota con q, activo o sucursal, o pagina con un limit numérico y offset."]}`, en la misma consulta (lee como máximo 5,001 filas, sin `COUNT`). Con `offset` mayor a 0 → `400 {"offset": ["No aplica con limit=all."]}`. Para el pase de lista y la nómina, en lugar de encadenar páginas de 500. Sólo los selectores de RH: los demás `selector/` (catálogo, WMS, clientes y usuarios) siguen respondiendo `400` a `limit=all`.
  - `q`: cada palabra en `numero_empleado`, `nombre` o apellidos (nunca CURP, RFC ni NSS).
  - `activo`: sin él o `true`, sólo activos; `false`, sólo inactivos; `todos`, ambos (`1`/`0` = `true`/`false`).
  - `sucursal` (#1671): uno o varios ids, `?sucursal=3`, `?sucursal=1,3` o repetido (`?sucursal=1&sucursal=3`); máx. 500. Superusuario y admin de empresa: cualquier sucursal de la empresa activa; una de otra empresa no amplía nada. Los demás (#1932): solo sus sucursales de la empresa activa (las de `mis-sucursales/`: M2M y `sucursal_default`); cualquier otra, aunque sea de su empresa o de otra, → `400 {"sucursal": ["No es una sucursal de tu empresa a la que tengas acceso."]}`, también con `ids` o `limit=all`. Solo valida lo que viene en el parámetro: sin `sucursal` sigue regresando toda la empresa (pase de lista y formularios de RH), así que es coherencia del filtro, no control de acceso. Una consulta más, solo cuando viene `sucursal` y no eres superusuario ni admin.
  - `ids=1,2,3` (máx. 500): resuelve lo ya elegido, activo o no, sin aplicar `q` ni los filtros; sin `limit`, todos en una página.
  - Un valor inválido (`limit=0`, `activo=quizas`, `sucursal=1,x`, más de 500 ids...) → `400` con la clave del parámetro, p. ej. `{"sucursal": ["Debe ser un entero válido."]}`; se valida también con `ids`.

**Body — Crear / Editar**

Solo se requieren los campos marcados con `*`. El resto es opcional (blank).

```json
{
  "empresa": 1,
  "sucursal": 2,
  "departamento": 3,
  "puesto": 5,
  "turno": 1,
  "numero_empleado": "EMP-002",
  "nombre": "Ana",
  "apellido_paterno": "López",
  "apellido_materno": "Martínez",
  "fecha_nacimiento": "1995-06-20",
  "sexo": "F",
  "estado_civil": "soltero",
  "nacionalidad": "Mexicana",
  "lugar_nacimiento": "Guadalajara, Jal.",
  "curp": "LOMA950620MJCSN09",
  "rfc": "LOMA950620XXX",
  "nss": "98765432101",
  "infonavit": "INF-987",
  "tipo_sangre": "A+",
  "alergias": "Ninguna",
  "enfermedades_cronicas": "Asma (controlada)",
  "email": "ana@empresa.com",
  "telefono": "3312345678",
  "calle": "Av. Revolución",
  "numero_exterior": "456",
  "numero_interior": null,
  "colonia": "Lomas del Country",
  "codigo_postal": "44620",
  "ciudad": "Guadalajara",
  "estado": "Jalisco",
  "banco": "BBVA",
  "cuenta_bancaria": "012180012345678901",
  "clabe": "012180012345678901",
  "moneda_pago": "MXN",
  "nombre_emergencia": "Carlos López",
  "parentesco_emergencia": "Padre",
  "telefono_emergencia": "3387654321",
  "email_emergencia": "carlos@mail.com",
  "foto_url": null,
  "observaciones": "Embarque 2do trimestre 2025",
  "fecha_ingreso": "2024-01-15",
  "fecha_baja": null
}
```

**Validaciones automáticas backend** (no dependen de frontend):

- `curp`: exactamente 18 caracteres
- `rfc`: 12 (moral) o 13 (física) caracteres
- `nss`: 11 dígitos
- `clabe`: 18 dígitos
- `numero_empleado + empresa`: único (no puede repetirse dentro de la misma empresa)
- Fechas: `fecha_nacimiento < fecha_ingreso`; `fecha_baja > fecha_ingreso`

**Response — GET /empleados/EMP-002/**

```json
{
  "id": 2,
  "numero_empleado": "EMP-002",
  "nombre": "Ana",
  "apellido_paterno": "López",
  "activo": true,
  "fecha_ingreso": "2024-01-15",
  "sucursal_nombre": "Zapopan",
  "departamento_nombre": "Producción",
  "puesto_nombre": "Operador",
  "turno_nombre": "Matutino",
  "creado_en": "2025-09-01T10:00:00Z"
}
```

---

### 2) Asistencia — Control de entradas y salidas

**Endpoints CRUD**:

- **Listado**: `GET /api/v1/hr/asistencias/`
  - **Query params**: `empleado`, `turno`, `estado`, `fecha`, `fecha__gte`, `fecha__lte`
  - **Search**: empleado (`numero_empleado`, `nombre`, `apellido_paterno`, `apellido_materno`), `observaciones`
  - **Ordering**: `fecha`, `hora_entrada`, `hora_salida`, `minutos_retardo`
- **Crear manual**: `POST /api/v1/hr/asistencias/` (solo RH)
- **Detalle**: `GET /api/v1/hr/asistencias/{id}/`
- **Editar**: `PUT / PATCH /api/v1/hr/asistencias/{id}/`
- **Eliminar (soft)**: `DELETE /api/v1/hr/asistencias/{id}/`
- **Datos del empleado** (solo lectura, en listado, detalle, alta, edición y las respuestas del checador): `empleado_nombre`, `empleado_activo` y `numero_empleado` (#1672: el mismo nombre que en `empleados/` y su selector). `empleado_numero` trae el mismo valor y está **obsoleto**: se retira cuando el front lea `numero_empleado`.

**Estados de Asistencia** (automáticos, no se envían en body):
| Valor | Significado |
|---|---|
| `puntual` | Llegada ≤ tolerancia_retardo |
| `retardo` | Llegada > tolerancia |
| `falta` | Sin registro de entrada al cierre del día |
| `salida_temprano` | Hora_salida antes de turno |
| `justificada` | Falta justificada por permiso/vacaciones |

#### 2.1 Registrar Entrada (checador)

- **Endpoint**: `POST /api/v1/hr/asistencias/registrar_entrada/`
- **Propósito**: UI de reloj checador (solo empleado_id obligatorio)

**Body**

```json
{
  "empleado_id": 1,
  "fecha": "2025-09-01",
  "hora": "2025-09-01 08:05:00"
}
```

- `fecha`: opcional. Default = `hoy` (fecha local del server).
- `hora`: opcional. Default = `now()`.

**Response 200** (cálculos automáticos):

```json
{
  "id": 50,
  "empleado": 1,
  "turno": 1,
  "fecha": "2025-09-01",
  "hora_entrada": "2025-09-01T08:05:00Z",
  "hora_salida": null,
  "estado": "retardo",
  "minutos_retardo": 5,
  "minutos_tolerancia": 5,
  "horas_normales": null,
  "horas_extra": null,
  "observaciones": null,
  "autorizado_por": null
}
```

- **409**: el registro del día ya tiene entrada.
- **400**: el registro del día es una falta (`estado: "falta"`). La checada no la reemplaza; se corrige editando el registro (`PATCH /api/v1/hr/asistencias/{id}/`). Una falta `justificada` sí se completa con la checada.

#### 2.2 Registrar Salida (checador)

- **Endpoint**: `POST /api/v1/hr/asistencias/registrar_salida/`

**Body**

```json
{
  "empleado_id": 1,
  "fecha": "2025-09-01",
  "hora": "2025-09-01 19:00:00"
}
```

**Response 200** (horas automáticas):

```json
{
  "id": 50,
  "hora_salida": "2025-09-01T19:00:00Z",
  "estado": "retardo",
  "horas_normales": "8.00",
  "horas_extra": "2.00",
  "minutos_retardo": 5
}
```

**Fórmulas automáticas backend**:

- `horas_normales = min(horas_trabajadas, turno.horas_base_diarias)`
- `horas_extra = max(0, horas_trabajadas - turno.horas_base_diarias)`

---

### 3) Control de Horas (actividades específicas / OP)

Registro granular de tiempo invertido por tarea. Se puede vincular a una Asistencia o a una Orden de Producción.

- **Listado**: `GET /api/v1/hr/control-horas/`
  - **Query params**: `empleado`, `tipo`, `op`, `fecha`, `fecha__gte`, `fecha__lte`
  - **Search**: empleado (`numero_empleado`, `nombre`, `apellido_paterno`, `apellido_materno`), `descripcion`
  - **Ordering**: `fecha`, `hora_inicio`, `hora_fin`, `horas_trabajadas`
- **CRUD**: estándar

**Body**

```json
{
  "empleado": 1,
  "asistencia": 50,
  "tipo": "produccion",
  "op": 123,
  "fecha": "2025-09-01",
  "hora_inicio": "09:00:00",
  "hora_fin": "12:00:00",
  "descripcion": "Bordado pedido 1250",
  "cantidad_producida": 45
}
```

- `horas_trabajadas`: **automático** (backend calcula `hora_fin - hora_inicio` en save()). No lo mandar.
- `op`: nullable (FK opcional a OrdenProduccion del módulo producción).

---

### 4) Contratos (historial laboral)

- **Listado**: `GET /api/v1/hr/contratos/`
  - **Query params**: `empleado`, `tipo`, `estado`, `activo`, `fecha_inicio__gte/__lte`, `fecha_fin__gte/__lte`
  - **Search**: empleado (`numero_empleado`, `nombre`, `apellido_paterno`, `apellido_materno`), `observaciones`, `prestaciones` (ya no `archivo_url`, #1802)
  - **Ordering**: `fecha_inicio`, `fecha_fin`, `salario`
- **CRUD**: estándar
  - `creado_por` lo pone el backend = `request.user`. **No mandar en body.**

**Body — Crear**

```json
{
  "empleado": 1,
  "tipo": "indefinido",
  "fecha_inicio": "2024-01-15",
  "fecha_fin": null,
  "salario": "25000.00",
  "periodicidad_pago": "quincenal",
  "estado": "activo",
  "jornada": "40 horas/semana",
  "lugar_trabajo": "Planta Zapopan",
  "funciones_clave": "Operación, mantenimiento preventivo, reportes diarios",
  "prestaciones": "Aguinaldo 30 días + Prima vacacional 25% + 15 días vacaciones + IMSS + Infonavit",
  "archivo_url": "https://contratos/EMP-001-indefinido.pdf",
  "observaciones": "Renovación después de periodo prueba"
}
```

**Tipos de contrato**: `prueba` / `indefinido` / `definido` / `temporada` / `honorarios` / `practicas`.
**Estados**: `activo` / `inactivo` / `vencido` / `rescindido`.

**Regla validada backend**:

- Un empleado **solo puede tener 1 contrato con `estado=activo`**. Si intentas crear un 2do activo → `400 Bad Request`.

---

### 5) Vacaciones

**Flujo completo**: Solicitud pendiente → Aprobar / Rechazar (con auditoría del usuario que autorizó).

- **Listado**: `GET /api/v1/hr/vacaciones/`
  - **Query params**: `empleado`, `estado`, `fecha_inicio__gte`, `fecha_fin__lte`, `fecha_solicitud__gte`, `fecha_solicitud__lte`
  - **Search**: empleado (`numero_empleado`, `nombre`, `apellido_paterno`, `apellido_materno`), `motivo`, `motivo_rechazo`
  - **Ordering**: `fecha_solicitud`, `fecha_inicio`, `fecha_fin`, `dias_solicitados`
- **Crear solicitud**: `POST /api/v1/hr/vacaciones/`
- **Detalle**: `GET /api/v1/hr/vacaciones/{id}/`
- **Editar**: `PUT / PATCH /api/v1/hr/vacaciones/{id}/` (solo si `estado=pendiente`)
- **Eliminar (soft)**: `DELETE /api/v1/hr/vacaciones/{id}/`

**Estados**: `pendiente` / `aprobado` / `rechazado`.

#### 5.1 Crear solicitud (empleado / RH)

**Body**

```json
{
  "empleado": 1,
  "fecha_inicio": "2025-12-20",
  "fecha_fin": "2025-12-31",
  "dias_solicitados": 10,
  "dias_disponibles_al_momento": 12,
  "motivo": "Navidad con familia en Puerto Vallarta"
}
```

Campos auto-set por backend (**no mandar**):

- `solicitado_por = request.user`
- `fecha_solicitud = now()`
- `estado = "pendiente"`

#### 5.2 Aprobar solicitud

- **Endpoint**: `POST /api/v1/hr/vacaciones/{id}/aprobar/`
- **Body**: vacío `{}`

**Response 200**

```json
{
  "id": 5,
  "estado": "aprobado",
  "autorizado_por": 3,
  "fecha_aprobacion": "2025-09-05T14:25:00Z"
}
```

#### 5.3 Rechazar solicitud

- **Endpoint**: `POST /api/v1/hr/vacaciones/{id}/rechazar/`

**Body**

```json
{
  "motivo_rechazo": "Staff insuficiente en esas fechas (3 empleados más piden mismo periodo)"
}
```

**Response 200**

```json
{
  "id": 5,
  "estado": "rechazado",
  "rechazado_por": 3,
  "fecha_rechazo": "2025-09-05T14:25:00Z",
  "motivo_rechazo": "Staff insuficiente..."
}
```

**Regla**: No se puede aprobar o rechazar una solicitud ya procesada (estado ≠ pendiente) → `400`.

**Permiso**: `aprobar/` y `rechazar/` (de vacaciones y de permisos/ausencias) exigen `D-RH`; sin él → `403` (#1319). Superusuario y admin de empresa pasan.

---

### 6) Permisos / Ausencias

Mismo flujo que Vacaciones (pendiente → aprobar / rechazar). Campos adicionales.

- **Listado**: `GET /api/v1/hr/permisos-ausencias/`
  - **Query params**: `empleado`, `tipo`, `estado`, `con_goce_sueldo`, `fecha_inicio__gte`, `fecha_fin__lte`, `fecha_solicitud__gte`, `fecha_solicitud__lte`
  - **Search**: empleado (`numero_empleado`, `nombre`, `apellido_paterno`, `apellido_materno`), `motivo`, `motivo_rechazo`
  - **Ordering**: `fecha_solicitud`, `fecha_inicio`, `fecha_fin`
- **Crear solicitud**: `POST /api/v1/hr/permisos-ausencias/`
- **Aprobar / Rechazar**: `POST /permisos-ausencias/{id}/aprobar/` y `POST /permisos-ausencias/{id}/rechazar/` (mismo body que vacaciones)

**Body — Crear Permiso**

```json
{
  "empleado": 1,
  "tipo": "incapacidad",
  "fecha_inicio": "2025-09-08",
  "fecha_fin": "2025-09-10",
  "hora_inicio": null,
  "hora_fin": null,
  "con_goce_sueldo": true,
  "motivo": "Gripe severa. Certificado médico IMSS adjunto en URL",
  "documento_url": "https://incapacidades/EMP-001-sept.pdf"
}
```

**Tipos `tipo`**: `permiso` / `incapacidad` / `falta_injustificada` / `comision` / `estudios` / `otro`.

---

### 7) Incidencias

Bitácora de eventos: retardos acumulados, faltas, problemas de conducta, reconocimientos.

- **Listado**: `GET /api/v1/hr/incidencias/`
  - **Query params**: `empleado`, `tipo`, `gravedad`, `estado`, `activo`, `fecha`, `fecha__gte`, `fecha__lte`
  - **Search**: empleado (`numero_empleado`, `nombre`, `apellido_paterno`, `apellido_materno`), `descripcion`, `acciones_tomadas`
  - **Ordering**: `fecha`, `fecha_reporte`, `gravedad`, `estado`
- **CRUD**: estándar
  - `reportado_por = request.user` y `fecha_reporte = now()` (auto, no mandar)

**Body — Crear**

```json
{
  "empleado": 1,
  "tipo": "retardo",
  "gravedad": "baja",
  "fecha": "2025-09-01",
  "descripcion": "3er retardo del mes por tráfico. Llegó 45 min tarde.",
  "acciones_tomadas": "Amonestación verbal. Se cita a junta el miércoles 10.",
  "documento_url": null,
  "estado": "abierto"
}
```

**`tipo`**: `retardo` / `falta` / `conducta` / `actitud` / `rendimiento` / `accidente` / `reconocimiento` / `otro`.
**`gravedad`**: `baja` / `media` / `alta`.
**`estado`**: `abierto` (default) / `cerrado`.

---

### 8) Nómina (percepciones / deducciones / neto calculado)

- **Listado**: `GET /api/v1/hr/nominas/`
  - **Query params**: `empleado`, `sucursal`, `estado`, `periodo_inicio__gte/__lte`, `periodo_fin__gte/__lte`, `fecha_pago__gte/__lte`
  - **Search**: empleado (`numero_empleado`, `nombre`, `apellido_paterno`, `apellido_materno`), `observaciones`
  - **Ordering**: `periodo_inicio`, `fecha_pago`, `neto`, `total_percepciones`, `total_deducciones`
- **CRUD**: `POST /api/v1/hr/nominas/`, `GET /{id}/`, `PUT/PATCH /{id}/`, `DELETE /{id}/` (soft)
- `creado_por = request.user` y `fecha_generacion = now()` (auto). No mandar.
- `empresa`, `sucursal` y `empleado` deben ser de la misma empresa, y `sucursal` la del empleado (alta y edición, también superusuario) → si no, `400` por campo.
- **Permisos**: `R-RH` consultar; `E-RH` crear, editar, `calcular_totales` y `generar_periodo`; `D-RH` pagar, cancelar y borrar. Superusuario y admin de empresa pasan siempre. Sin la clave → `403`.
- **Estado** (mismo PATCH): nace `pendiente`; solo `pendiente`→`pagada` (exige `fecha_pago` ≤ hoy y `neto` > 0) o `pendiente`→`cancelada`. `pagada` y `cancelada` son terminales: cualquier PATCH → `400`. `DELETE` solo en `pendiente`.
- **Traslapes**: una nómina vigente del mismo empleado que se cruce con el periodo (no solo el idéntico) → `400 {"empleado"}` (`409` en `generar_periodo`).

**Estados nómina**: `pendiente` / `autorizada` / `pagada` / `cancelada`.

#### 8.1 Crear / Editar Nómina individual (Nested + Detalles)

Body puede incluir `detalles[]`. Si va incluido, el backend reemplaza cualquier detalle anterior por el nuevo arreglo.

**Body — Crear**

```json
{
  "empresa": 1,
  "sucursal": 2,
  "empleado": 1,
  "periodo_inicio": "2025-09-01",
  "periodo_fin": "2025-09-15",
  "fecha_pago": "2025-09-20",
  "estado": "pendiente",
  "salario_base": "25000.00",
  "dias_pagados": 15,
  "horas_extra_pagadas": "4.00",
  "observaciones": "Quincena septiembre 1-15. Incluye 4 hrs extra día 5.",
  "detalles": [
    {
      "codigo": "PER001",
      "concepto": "Salario base",
      "tipo": "percepcion",
      "cantidad": 1,
      "unidad": "MXN",
      "monto": "12500.00"
    },
    {
      "codigo": "PER002",
      "concepto": "Horas extra x2",
      "tipo": "percepcion",
      "cantidad": 4,
      "unidad": "MXN",
      "monto": "1613.00"
    },
    {
      "codigo": "DED001",
      "concepto": "ISR",
      "tipo": "deduccion",
      "cantidad": 1,
      "unidad": "MXN",
      "monto": "1150.00"
    },
    {
      "codigo": "DED002",
      "concepto": "IMSS",
      "tipo": "deduccion",
      "cantidad": 1,
      "unidad": "MXN",
      "monto": "525.00"
    },
    {
      "codigo": "DED003",
      "concepto": "Infonavit",
      "tipo": "deduccion",
      "cantidad": 1,
      "unidad": "MXN",
      "monto": "750.00"
    }
  ]
}
```

**`tipo` detalle**: `percepcion` / `deduccion`.

**Response 201** (campos calculados automáticamente):

```json
{
  "id": 101,
  "total_percepciones": "14113.00",
  "total_deducciones": "2425.00",
  "neto": "11688.00",
  "fecha_generacion": "2025-09-01T10:30:00Z",
  "creado_por": 5,
  "detalles": [
    {
      "id": 501,
      "codigo": "PER001",
      "concepto": "Salario base",
      "tipo": "percepcion",
      "monto": "12500.00"
    },
    { "...": "..." }
  ]
}
```

**Fórmula backend**: `neto = total_percepciones - total_deducciones`. Se recalcula solo cada save() de Nómina o NominaDetalle.

#### 8.2 Re-calcular totales de una nómina existente

- **Endpoint**: `POST /api/v1/hr/nominas/{id}/calcular_totales/`
- **Body**: vacío `{}`
- **Casos de uso**: editaste detalles por fuera del nested, o ajustaste salario base.

Response 200: misma shape que Response 201 (con totales actualizados).

#### 8.3 Generar período completo (lote de nóminas)

- **Endpoint**: `POST /api/v1/hr/nominas/generar_periodo/`
- **Propósito**: crear nómina para TODOS los empleados activos de la empresa (o de una sucursal específica).
- Fechas (`periodo_inicio`, `periodo_fin`, `fecha_pago`) como string `YYYY-MM-DD`; cualquier otro valor → `400` con el campo.
- Cualquier rango. Incluye a quien trabajó algún día del periodo (`fecha_ingreso` ≤ fin y `fecha_baja` vacía o ≥ inicio), aunque ya esté inactivo.
- `dias_pagados` = días trabajados dentro del periodo; percepción = salario / 30 × días. Salario del contrato activo que cubra esos días; si no hay, el del puesto.

**Body**

```json
{
  "periodo_inicio": "2025-09-01",
  "periodo_fin": "2025-09-15",
  "sucursal_id": 2,
  "fecha_pago": "2025-09-20"
}
```

- `sucursal_id`: opcional. Si no se envía → todas las sucursales de la empresa.
- `salario_base`: auto = `puesto.salario_base` si existe, si no `contrato_activo.salario`, si no `null`.
- Auto-crea detalle único: `PER001 Salario base quincenal = (salario/30)*15` redondeado a 2 decimales.

**Response 201**

```json
{
  "creadas": 45,
  "ids": [101, 102, 103, 104, "... 45 totales"]
}
```

---

### 9) Productividad (metas por empleado / departamento)

- **Listado**: `GET /api/v1/hr/productividad/`
  - **Query params**: `empleado`, `departamento`, `estado`, `fecha__gte`, `fecha__lte`, `meta_unidad`
  - **Search**: empleado (`numero_empleado`, `nombre`, `apellido_paterno`, `apellido_materno`), `descripcion`
  - **Ordering**: `fecha`, `meta`, `resultado`
- **CRUD**: estándar
  - `creado_por = request.user` (auto)

**Body — Crear**

```json
{
  "empresa": 1,
  "departamento": 3,
  "empleado": 1,
  "fecha": "2025-09-01",
  "meta_unidad": 1,
  "meta": "100.00",
  "resultado": "95.50",
  "descripcion": "Piezas cosidas - OP 1250",
  "observaciones": "Paró 1 hora por mantenimiento preventivo",
  "estado": "confirmado"
}
```

- `meta_unidad`: FK al catálogo `UnidadMedida` de `nucleo` (`/api/v1/nucleo/unidades-medida/`; ej: 1 = pieza, 2 = docena).
- `meta_unidad_nombre` (solo lectura, #1673): el nombre de esa unidad, en listado, detalle, alta y edición, también si la unidad ya se dio de baja y el catálogo no la lista. Va en el encabezado porque la unidad es de la meta y el resultado; la API no publica renglones (`ProductividadDetalle`), así que no hay `detalles[]`. Sin consultas extra.
- `estado`: `borrador` / `confirmado`.

---

### 10) Evaluaciones

- **Listado**: `GET /api/v1/hr/evaluaciones/`
  - **Query params**: `empleado`, `evaluador`, `tipo`, `periodo`, `estado`, `fecha__gte/__lte`, `puntaje__gte/__lte`
  - **Search**: empleado (`numero_empleado`, `nombre`, `apellido_paterno`, `apellido_materno`), `comentarios`, `evaluador__nombre`
  - **Ordering**: `fecha`, `puntaje`, `periodo`
- **CRUD**: estándar

**Body**

```json
{
  "empleado": 1,
  "evaluador": 3,
  "tipo": "desempeno",
  "periodo": "anual",
  "fecha": "2025-08-30",
  "puntaje": "92.00",
  "resultado": "Supera expectativas",
  "objetivos_futuros": "Liderar grupo de 5 operadores en Q4",
  "estado": "completada",
  "comentarios": "Excelente desempeño anual. Cumplió el 104% de las metas de producción."
}
```

**`tipo`**: `desempeno` / `competencias` / `objetivos` / `prueba` / `anual`.
**`periodo`**: `mensual` / `trimestral` / `semestral` / `anual`.
**`estado`**: `pendiente` / `en_proceso` / `completada`.
`puntaje`: escala 0-100 con 2 decimales.

---

### 11) Capacitaciones

- **Listado**: `GET /api/v1/hr/capacitaciones/`
  - **Query params**: `empleado`, `estado`, `institucion`, `fecha_inicio__gte/__lte`, `fecha_fin__gte/__lte`, `calificacion__gte/__lte`
  - **Search**: empleado (`numero_empleado`, `nombre`, `apellido_paterno`, `apellido_materno`), `nombre`, `institucion` (ya no `constancia_url`, #1802)
  - **Ordering**: `fecha_inicio`, `fecha_fin`, `horas`, `calificacion`
- **CRUD**: estándar

**Body**

```json
{
  "empleado": 1,
  "nombre": "Seguridad Industrial — Manejo de Montacargas",
  "institucion": "IMSS / STPS",
  "fecha_inicio": "2025-09-10",
  "fecha_fin": "2025-09-12",
  "horas": 16,
  "proveedor": "Instructor Certificado 1234",
  "costo": "2500.00",
  "moneda": "MXN",
  "lugar": "Aula capacitaciones Planta Zapopan",
  "objetivos": "Certificar en manejo seguro de montacargas clase I",
  "contenido": "Teórico 6h + Práctico 10h + Examen",
  "estado": "inscrito",
  "calificacion": null,
  "asistio": null,
  "aprobado": null,
  "constancia_url": null,
  "comentarios": null
}
```

**`estado`**: `inscrito` / `en_curso` / `finalizado` / `cancelado`.

---

### 12) Dashboard RH (página principal del módulo)

- **Endpoint**: `GET /api/v1/hr/dashboard/`
- **Propósito**: cards del dashboard. Un solo request → toda la foto del día/mes.

**Query params (todos opcionales)**:
| Param | Tipo | Función |
|---|---|---|
| `sucursal_id` | int | Filtra todas las métricas por sucursal |
| `departamento_id` | int | Filtra todas las métricas por departamento |
| `fecha` | YYYY-MM-DD | Usa esta fecha como "hoy" para asistencias (default hoy server) |

**Response 200** (único JSON, siempre mismo shape):

```json
{
  "empleados_activos": 45,
  "altas_mes": 2,
  "bajas_mes": 1,
  "asistencias_hoy": {
    "total_registradas": 40,
    "puntual": 35,
    "retardo": 3,
    "falta": 2,
    "salida_registrada": 10,
    "sin_registrar": 5
  },
  "vacaciones_pendientes": 4,
  "permisos_pendientes": 2,
  "horas_extra_semana": "24.50",
  "incidencias_abiertas": 7,
  "nominas": {
    "pendientes_pagar": 45,
    "neto_total_periodo_actual": "486125.00"
  },
  "distribucion_por_departamento": [
    {
      "departamento__id": 3,
      "departamento__nombre": "Producción",
      "total": 20
    },
    { "departamento__id": 4, "departamento__nombre": "Ventas", "total": 10 },
    { "departamento__id": 2, "departamento__nombre": "RH", "total": 5 }
  ],
  "distribucion_por_sucursal": [
    { "sucursal__id": 2, "sucursal__nombre": "Zapopan", "total": 45 },
    { "sucursal__id": 5, "sucursal__nombre": "Tlaquepaque", "total": 0 }
  ],
  "rotacion_mes": {
    "altas": 2,
    "bajas": 1,
    "tasa_porcentual": 6.67
  },
  "capacitaciones_en_curso": 3,
  "evaluaciones_pendientes": 12
}
```

**Fórmulas**:

- `tasa_porcentual = 100 * (altas + bajas) / empleados_activos` redondeado a 2 decimales.
- `sin_registrar = max(0, empleados_activos - total_registradas)` (hoy).
- `horas_extra_semana`: Suma de `horas_extra` de Asistencia con fecha entre lunes-domingo de la semana actual.

---

### Errores comunes

| HTTP              | Motivo                                         | Shape detalle                                                                   |
| ----------------- | ---------------------------------------------- | ------------------------------------------------------------------------------- |
| `400 Bad Request` | Validación fallida                             | `{ "campo": ["Mensaje."], "non_field_errors": ["Otro mensaje"] }`               |
| `403 Forbidden`   | Usuario sin empresa o cross-empresa en @action | `{ "detail": "No autorizado." }`                                                |
| `404 Not Found`   | Registro no existe / otra empresa              | `{ "detail": "Not found." }`                                                    |
| `409 Conflict`    | DELETE con dependencias FK que lo protegen     | `{ "detail": "No se puede eliminar: dependencias en Contratos, Asistencias." }` |

---

## 📈 13. Planeación

### Tablero de rotación

`GET /api/v1/planeacion/tablero-rotacion/`

Sirve a la junta semanal de planeación: qué producto terminado se vende más, cuál casi no se vende (candidatos a descontinuar) y cuánto resurtir. No incluye muestras ni pedidos especiales.

- **Permiso:** exige `R-PRODUCCION` (el mismo código de la regla `/manufacturing` del frontend); sin él responde `403`. Superusuario y admin de empresa pasan siempre; sólo cuentan los roles y overrides de la empresa activa y un override DENY gana al rol (EC-875).
- **Alcance:** siempre la empresa activa del usuario, también para el superusuario. El permiso se revisa antes que la empresa: sin empresa activa no cuenta ningún rol (todos son de una empresa), así que un usuario normal sin empresa recibe `403`. Solo llegan al `400` ("Tu usuario no tiene una empresa activa.") quienes pasan el permiso sin rol: superusuario, admin de empresa o un override GRANT global de `R-PRODUCCION`.
- **Sucursales:** admin de empresa y superusuario ven toda la empresa; el resto, solo sus sucursales permitidas. Con `sucursal`, venta, existencia, en proceso y capacidad usan el mismo alcance (una sucursal ajena a la empresa o fuera de alcance responde `400`).
- **Importes:** `importe_por_moneda` (`{"MXN": …, "USD": …}`, por fila y en `resumen`) nunca suma monedas distintas. `importe_vendido` por fila es el total solo si todo es de una moneda, si no `null`; ya no viene en `resumen`. Todo requiere permiso de importes de pedido (contabilidad de ventas o de compras); sin él llega `null`. No se puede ordenar por `importe_vendido` (`400`): mezclaría monedas.
- **Orden:** total y estable (desempate por nombre, SKU y ids), también para los nulos, así la paginación no repite ni salta filas.
- **Validación:** con `agrupar=producto`, `fabricacion=ALCANZA|NO_ALCANZA` y `ordering=fabricable_con_existencia|sku` responden `400`. `?sucursal` solo acepta sucursales activas. En `necesidades-materia-prima`, `ordering`, `page` o `page_size` responden `400`.
- **Velocidad:** consultas fijas, sin importar cuántos artículos haya. Medido en la BD real (sin contar la autenticación):
  - Cálculo: **8** en el tablero y en el consolidado de necesidades (universo, venta agrupada, importe por moneda, serie semanal, existencias, OPs abiertas, BOM e insumos); **3** con `variante` (variante, BOM e insumos).
  - Usuario normal con `R-PRODUCCION`: + 1 del permiso (overrides y roles en una sola consulta) + 1 de las claves de departamento para los importes + 1 de la empresa activa + 1 de sus sucursales visibles = **12** (tablero y consolidado) y **7** (con `variante`).
  - Admin de empresa (y superusuario): no consulta permisos, claves ni sucursales, solo + 1 de la empresa = **9** y **4**.
  - Con `?sucursal=` se suma 1 consulta que la valida (13 para el usuario normal en el tablero).
  - Medido el 2026-11-21: 9 (admin) y 12 (usuario normal) en tablero y consolidado.

**Origen de los datos**

| Dato | De dónde sale |
|---|---|
| Universo | Variantes activas de productos activos con tipo `PT` (producto terminado) |
| Venta | Piezas de pedidos de **venta** autorizados o en proceso (sin muestras, errores ni cancelados). Fecha = alta del pedido (`created_at`). No se usa `fecha_confirmacion`: es la fecha compromiso y puede ser futura (EC-875) |
| Importe | Piezas × precio de la talla (o del renglón), en la moneda del pedido |
| Existencia | Suma de existencias en los almacenes de la empresa |
| En proceso | Piezas ordenadas en OPs abiertas (pendiente, preparación, en producción, revisión, detenida) |

**Parámetros** (todos opcionales; un valor vacío cuenta como si no viniera)

| Parámetro | Default | Uso |
|---|---|---|
| `semanas` | 12 | Periodo de análisis (1–104): los últimos `semanas × 7` días locales completos, hoy incluido (`desde`–`hasta`). La tendencia lo compara con las `semanas` anteriores |
| `semanas_objetivo` | 8 | Semanas de inventario que se quieren cubrir (1–52) |
| `dias_sin_venta` | 90 | A partir de cuántos días sin venta un artículo es `SIN_VENTA` (1–730) |
| `agrupar` | `variante` | `variante` (SKU) o `producto` (modelo, suma sus variantes) |
| `producto`, `categoria`, `sucursal` | — | Filtros por id (`sucursal` acota venta, existencia, en proceso y capacidad) |
| `buscar` | — | Texto en SKU, nombre de producto o variante |
| `clase` | — | `A`, `B` o `C` |
| `estado` | — | `RESURTIR`, `SOBREINVENTARIO`, `LENTO`, `SIN_VENTA`, `OK` |
| `solo_candidatos` | `false` | Solo candidatos a descontinuar |
| `ordering` | `-vendido_periodo` | `vendido_periodo`, `venta_semanal`, `tendencia_pct`, `existencia`, `en_proceso`, `disponible`, `cobertura_semanas`, `resurtido_sugerido`, `dias_sin_venta`, `ultima_venta`, `nombre`, `sku`, `clase_abc`; con `-` es descendente. Los nulos van al final |
| `page`, `page_size` | 1, 50 | Paginación (`page_size` máx. 500) |

Un valor inválido responde `400` con el campo.

**Cálculos por fila**

- `venta_semanal` = `vendido_periodo` / `semanas`.
- `disponible` = `existencia` + `en_proceso`.
- `cobertura_semanas` = `disponible` / `venta_semanal` (`null` si no hubo venta).
- `tendencia_pct` = cambio contra el periodo anterior (`null` si antes no se vendió).
- `resurtido_sugerido` = `venta_semanal` × `semanas_objetivo` − `disponible`, redondeado hacia arriba; mínimo 0.
- `clase_abc`: Pareto por piezas del periodo. **A** hasta el 80 % acumulado, **B** hasta el 95 %, **C** el resto, incluido lo que no se vendió. Se calcula sobre todo el universo filtrado por `producto`/`categoria`/`buscar`, antes de `clase`/`estado`/paginación.
- `estado` (en este orden de prioridad):
  1. `SIN_VENTA`: nunca vendido o sin venta en `dias_sin_venta`.
  2. `RESURTIR`: `resurtido_sugerido` > 0.
  3. `SOBREINVENTARIO`: cobertura mayor al doble de `semanas_objetivo`.
  4. `LENTO`: clase C con venta.
  5. `OK`: el resto.
- `candidato_descontinuar`: `SIN_VENTA`, o `LENTO`/`SOBREINVENTARIO` con tendencia negativa.
- `serie_semanal`: piezas por semana del periodo, de la más antigua a la actual (para sparkline).

**Capacidad de fabricación (por variante, con su BOM activo)**

- `tiene_bom`: la variante tiene un BOM activo con insumos activos.
- `fabricable_con_existencia`: cuántas piezas alcanzan con la materia prima en existencia de la empresa; lo define el insumo que menos alcanza.
- `limitante`: ese insumo (`componente_id`, `componente_nombre`).
- `puede_fabricar_resurtido`: si `fabricable_con_existencia` ≥ `resurtido_sugerido`. Es `null` si no hay resurtido o no hay BOM.
- `bom_con_alertas`: algún renglón del BOM pide una unidad distinta a la del inventario del insumo (p. ej. `cm` contra `m`), o tiene cantidad 0.
- `variantes_con_bom` (solo con `agrupar=producto`): cuántas variantes del producto tienen BOM activo.

Reglas del cálculo, las mismas que el consumo real de la OP:
- Por pieza se requiere `cantidad × (1 + desperdicio/100)`.
- Cuentan todos los insumos activos del BOM.
- No convierte unidades.
- Cada SKU se calcula solo: dos SKUs que comparten tela no pueden fabricar los dos su máximo a la vez. Para el total usa `necesidades-materia-prima/`.

Con `agrupar=producto`, `fabricable_con_existencia`, `limitante` y `puede_fabricar_resurtido` llegan `null`; `tiene_bom` y `bom_con_alertas` llegan como booleano (alguna variante con BOM / con alertas) y se agrega `variantes_con_bom`.

Filtro extra: `fabricacion=SIN_BOM|ALCANZA|NO_ALCANZA`. `ALCANZA` y `NO_ALCANZA` se refieren al resurtido sugerido. Se puede ordenar por `fabricable_con_existencia`.

`resumen` suma `con_bom`, `resurtir_sin_bom` y `resurtir_sin_material`.

**Respuesta**

Las cantidades (`vendido_periodo`, `vendido_periodo_anterior`, `existencia`, `en_proceso`, `disponible`, por fila y en `resumen`) son decimales y llegan como número con decimales (`652.0`); `resurtido_sugerido`, `serie_semanal`, `fabricable_con_existencia`, `pedidos` y `clientes` son enteros.

```json
{
  "parametros": {"semanas": 12, "semanas_objetivo": 8, "dias_sin_venta": 90, "agrupar": "variante", "desde": "2026-08-30", "hasta": "2026-11-21"},
  "resumen": {
    "articulos": 3187, "vendido_periodo": 4972.0, "vendido_periodo_anterior": 5787.0, "tendencia_pct": -14.1,
    "existencia": 6211643.0, "en_proceso": 336.0, "resurtido_sugerido": 1,
    "importe_por_moneda": {"MXN": 1466964.74, "USD": 785095.0},
    "por_clase": {"A": 36, "B": 51, "C": 3100},
    "por_estado": {"RESURTIR": 1, "SOBREINVENTARIO": 241, "LENTO": 6, "SIN_VENTA": 2938, "OK": 1},
    "candidatos_descontinuar": 2960,
    "con_bom": 3187, "resurtir_sin_bom": 0, "resurtir_sin_material": 0
  },
  "count": 3187, "page": 1, "page_size": 50,
  "results": [{
    "producto_id": 8549, "producto_nombre": "IMPERMEABLE MODELO MOTOCICLISTA 2 PZ VERDENEGRO",
    "categoria_id": 150, "categoria_nombre": "Impermeable",
    "variante_id": 2140, "sku": "3037100XG", "color": "BLANCO", "talla": "XG", "variantes": 1,
    "vendido_periodo": 652.0, "vendido_periodo_anterior": 0.0, "tendencia_pct": null, "venta_semanal": 54.33,
    "serie_semanal": [0, 0, 0, 652, 0, 0, 0, 0, 0, 0, 0, 0],
    "pedidos": 1, "clientes": 1, "ultima_venta": "2026-09-23", "dias_sin_venta": 59,
    "existencia": 1348.0, "en_proceso": 0.0, "disponible": 1348.0, "cobertura_semanas": 24.8,
    "resurtido_sugerido": 0, "importe_por_moneda": {"MXN": 253628.0}, "importe_vendido": 253628.0,
    "tiene_bom": true, "fabricable_con_existencia": 495,
    "limitante": {"componente_id": 14477, "componente_nombre": "SHIFON"},
    "bom_con_alertas": false, "puede_fabricar_resurtido": null,
    "clase_abc": "A", "participacion_pct": 13.11, "estado": "SOBREINVENTARIO", "candidato_descontinuar": false
  }]
}
```

Con `agrupar=producto` la fila trae además `"variantes_con_bom": 11` y `"fabricable_con_existencia": null`, `"limitante": null`.

**Paginación:** `count`, `page` y `page_size`; no hay `next`/`previous`. Una página fuera de rango responde `200` con `results: []` (p. ej. `?page=999` → `{"count": 3187, "page": 999, "page_size": 50, "results": []}`).

`resumen` es de todo el universo filtrado (no de la página). Con `agrupar=producto`, `variante_id`/`sku`/`color`/`talla` llegan `null`, `variantes` dice cuántas suma, y `pedidos`/`clientes` son la suma por variante (aproximada).

### Necesidades de materia prima

`GET /api/v1/planeacion/necesidades-materia-prima/`

Mismo permiso (`R-PRODUCCION`), mismo alcance y mismos parámetros que el tablero. Tiene dos modos.

**1. Consolidado del resurtido (sin `variante`)**

Toma las filas del tablero con los mismos filtros y `resurtido_sugerido` > 0, y suma por insumo lo que se necesita para fabricarlas (`agrupar` se ignora).

```json
{
  "parametros": {"...": "..."},
  "resumen": {"variantes_a_resurtir": 3, "piezas_a_resurtir": 1703, "variantes_sin_bom": 1,
              "componentes": 12, "componentes_con_faltante": 4, "componentes_unidad_inconsistente": 1},
  "componentes": [{
    "componente_id": 14479, "componente_nombre": "CAMBRIDGE CHOCOLATE", "unidad_inventario": "m",
    "unidades_bom": ["m"], "unidad_inconsistente": false,
    "requerido": 1520.0, "existencia": 980.0, "faltante": 540.0, "alcanza": false, "variantes": 2
  }],
  "variantes_sin_bom": [{"variante_id": 3117, "sku": "QA-D3-CFG-01", "producto_nombre": "CHALECO BOLIVIA CABALLERO", "resurtido_sugerido": 1}]
}
```

Los componentes van ordenados por faltante, de mayor a menor (primero los que no alcanzan). `faltante` es lo que hay que comprar. Las variantes sin BOM no se pueden calcular.

**2. Un SKU (`variante=<id>&cantidad=<piezas>`, `cantidad` default 1)**

Desglose del BOM de esa variante:
- Lo que hay de cada insumo, para cuántas piezas alcanza, y lo requerido y faltante para `cantidad`.
- `fabricable_con_existencia`, `limitante` y `puede_fabricar`.
- Responde `404` si la variante no es de la empresa.
- Sin BOM, devuelve `tiene_bom: false` y `materiales: []`.

Cada renglón de `materiales` trae: `componente_id`, `componente_variante_id` y `componente_variante_sku` (el color de la materia prima, `null` sin color; con color, `componente_nombre` es "Material - Color" y `existencia` la de esa variante), `componente_nombre`, `unidad_bom`, `unidad_inventario`, `unidad_inconsistente`, `obligatorio`, `por_pieza`, `existencia`, `alcanza_para`, `requerido`, `faltante`.

`cantidad` sin `variante` responde `400`.

