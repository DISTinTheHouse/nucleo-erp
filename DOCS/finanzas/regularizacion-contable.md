# Regularización contable y puesta en marcha

Auditoría de Facturama del 14 dic 2026. En la base remota la contabilización automática está apagada, no hay plan contable ni mapeo de conceptos, y hay datos viejos inconsistentes: POL-000008 contabilizada con 100.00 contra 99.99, 20 renglones de póliza sin póliza y 6 cobros con folio vacío.

Este documento dice cómo **ver** el problema, cómo **encender** la contabilización sin bloquear la emisión y qué **tratamiento** se propone para cada hallazgo. Ninguna corrección de datos se aplica sin autorización de contabilidad, y ningún registro fiscal o póliza se borra.

## 1. Herramientas

### Diagnóstico (solo lectura)

```bash
python manage.py diagnosticar_finanzas                 # todas las empresas
python manage.py diagnosticar_finanzas --empresa 3 --muestras 50
python manage.py diagnosticar_finanzas --json > diagnostico.json
```

- Corre en una transacción `READ ONLY` que se revierte al terminar: aunque se apunte a la base remota no puede escribir (PostgreSQL rechaza cualquier escritura).
- Aun así, lo recomendado es correrlo sobre una copia fresca (`erp_restore`, `USE_REMOTE_DB=False`; ver `CLAUDE.md`), como se hizo en la auditoría.
- `--muestras 0` lista todas las filas de cada hallazgo. La salida de texto omite los hallazgos en cero, salvo contabilización y balanza.

| Clave | Nivel | Qué revisa |
|---|---|---|
| `contabilizacion` | CRÍTICO si está encendida y faltan cuentas; REVISAR si está apagada y faltan | Interruptor, fecha de inicio y lo que falta para encender (sección 3) |
| `balanza` | CRÍTICO si no cuadra | Cargos contra abonos de todo lo contabilizado; Clientes contable contra el saldo de las CxC |
| `polizas_descuadradas` | CRÍTICO | Pólizas que cuentan en los reportes (Contabilizadas, o Canceladas con contrapóliza) cuyos cargos no son iguales a sus abonos al centavo (POL-000008) |
| `polizas_sin_renglones` | REVISAR | Contabilizadas sin renglones |
| `renglones_sin_poliza` | REVISAR | Renglones con `poliza` nula; la empresa se toma de su cuenta. No cuentan en ningún reporte |
| `cancelados_sin_contrapoliza` | CRÍTICO | Factura, cobro o nota cancelados cuya póliza sigue Contabilizada |
| `documentos_sin_poliza` | REVISAR | Solo con la contabilización encendida y desde la fecha de inicio |
| `cxc_saldo_distinto` | CRÍTICO | CxC vigentes cuyo saldo o estatus no es `total − cobros aplicados − notas emitidas` |
| `cxc_canceladas_con_saldo` | INFO | Por diseño (#574/#603) conservan su saldo |
| `facturas_emitidas_sin_cxc` | REVISAR | |
| `cobros_sin_folio` | REVISAR | Solo aplicados y activos. Un cobro en Borrador no tiene folio por diseño (#644) |
| `cobros_sobre_facturas_canceladas` | CRÍTICO | Cobro aplicado sobre una factura cancelada (caso F-00119) |
| `rep_vigentes_huerfanos` | CRÍTICO | REP vigente o sin confirmar que cita una factura cancelada |
| `notas_canceladas_con_cfdi_vigente` | CRÍTICO | Nota cancelada en el ERP con su CFDI de egreso vigente ante el SAT |
| `notas_emitidas_sin_cfdi` | REVISAR | Solo en la empresa que timbra con Facturama |
| `notas_folio_repetido` | REVISAR | Mismo folio en dos notas (sin distinguir mayúsculas ni espacios) |
| `uuid_repetidos` | CRÍTICO | Un UUID en dos documentos (facturas, notas, REP) |
| `timbrados_sin_confirmar` | REVISAR | `cfdi_pendiente` / `rep_pendiente`: se resuelven con `conciliar-cfdi/` |
| `cancelaciones_sat_en_espera` | INFO | Esperando que el receptor acepte |
| `cancelaciones_a_medias` | REVISAR | Cancelación ante el SAT sin respuesta de Facturama (reserva puesta) |

### Saldos de CxC (dry-run por omisión)

```bash
python manage.py regularizar_saldos_cxc --empresa 3                       # solo lista
python manage.py regularizar_saldos_cxc --empresa 3 --aplicar --cxc 812 --cxc 815 \
    --motivo "Autorizado por <contador>, <fecha>, <ticket>"
```

- Sin `--aplicar` no escribe nada: lista cada CxC con su saldo y estatus actuales y los esperados.
- Con `--aplicar` corrige **solo** las CxC indicadas en `--cxc`, con las filas bloqueadas, y vuelve a calcular el esperado antes de escribir. Una CxC ya correcta o cancelada se omite. Una que no es de la empresa detiene el comando sin escribir nada.
- Cambia solo `saldo` y `estatus`. Cada corrección deja un evento `REGULARIZAR_SALDO_CXC` en auditoría con lo de antes, lo de después, el motivo y el desglose (total, cobros aplicados, notas emitidas).
- No genera pólizas: el saldo de la CxC es un dato operativo y lo contable ya está en las pólizas de cada documento.

### Claves de idempotencia (#1823)

```bash
python manage.py purgar_claves_idempotencia --dry-run
python manage.py purgar_claves_idempotencia --dias 30
```

Programarlo diario. Borra en lotes de 5,000 las claves más viejas que la retención (mínimo 1 día; por omisión 30). Un reintento del front llega en segundos o minutos, así que 30 días sobran.

## 2. Plantilla del mapeo de cuentas

El motor no usa cuentas fijas: cada documento declara **conceptos** y la empresa dice qué cuenta de su catálogo responde a cada uno (`/configuraciones-contables/`). **Las cuentas las define contabilidad**; esta plantilla no propone ninguna.

`sembrar_plan_contable` crea un catálogo genérico de pruebas. **No** se corre en producción: sembraría cuentas que nadie autorizó.

| Concepto (`concepto` en la API) | Dónde se usa | Para encender | Cuenta (código y nombre) |
|---|---|---|---|
| Clientes (`Clientes`) | Cargo de la factura; abono del cobro y de la nota | Obligatorio | *contabilidad* |
| Ingresos por ventas (`IngresoVentas`) | Abono de la factura (total − IVA; se queda con el centavo de redondeo) | Obligatorio | |
| IVA trasladado (`IvaTrasladado`) | Abono de la factura; cargo de la nota | Obligatorio | |
| Devoluciones y rebajas sobre ventas (`DevolucionesSobreVentas`) | Cargo de la nota (total − IVA) | Obligatorio | |
| Proveedores (`Proveedores`) | Factura de proveedor y pago | Obligatorio* | |
| Compras / inventario (`ComprasInventario`) | Factura de proveedor | Obligatorio* | |
| IVA acreditable (`IvaAcreditable`) | Factura de proveedor | Obligatorio* | |
| Contrapartida de retiro sin documento (`ContrapartidaMovimientoCargo`) | Movimiento bancario manual | Obligatorio* | |
| Contrapartida de depósito sin documento (`ContrapartidaMovimientoAbono`) | Movimiento bancario manual | Obligatorio* | |
| Bancos (`Bancos`) | Cobro y pago, si la cuenta bancaria no tiene su cuenta contable | Obligatorio, salvo que **cada** cuenta bancaria activa tenga `cuenta_contable` | |
| Utilidad cambiaria (`UtilidadCambiaria`) / Pérdida cambiaria (`PerdidaCambiaria`) | Cobro en moneda extranjera a otro tipo de cambio que la factura | Obligatorio si hay cuentas bancarias que no son MXN | |
| Descuentos sobre ventas, Descuentos sobre compras, Gastos por compras | Aún no los usa el motor (el descuento va neto en Ventas) | No | |

\* CxP y bancos están fuera del alcance de esta auditoría, pero el interruptor es uno por empresa: encendido, esos documentos también generan póliza, y sin su cuenta responderían 400.

Cada cuenta debe ser de la empresa, **activa** y de **detalle** (`acepta_movimientos`); una cuenta acumulativa o dada de baja cuenta como faltante.

Preguntas para contabilidad antes de llenar la plantilla:

- **IVA trasladado cobrado contra pendiente de cobro.** Hoy hay una sola cuenta y el cobro no traspasa el IVA (`cobro_poliza_service.py`). Si se requiere separarlos para la declaración (el IVA se causa al cobrar), es un cambio del motor que se decide primero.
- **Centavo de redondeo.** Hoy lo absorben Ventas (factura) y Devoluciones (nota). Si se prefiere una cuenta de redondeo aparte, es un concepto nuevo.
- **Código agrupador del SAT.** `CuentaContable` no tiene ese campo. Si la contabilidad electrónica (catálogo y balanza XML) saldrá del ERP, hay que agregarlo.

## 3. Encender la contabilización sin bloquear la emisión

El backend ya no deja encender `contabilizacion_automatica` (`POST`/`PATCH /parametros-contabilidad/`) mientras falte alguna cuenta de la tabla anterior: responde `400 {"contabilizacion_automatica": [...]}` con la lista. `GET /configuraciones-contables/estado/` trae `faltan_para_encender` para mostrarlo antes de intentarlo. Apagarla siempre se permite.

Pasos:

1. Contabilidad entrega el catálogo real y llena la plantilla de la sección 2.
2. Dar de alta las cuentas (`/cuentas-contables/`) y el mapeo (`/configuraciones-contables/`) **con apagado**. Revisar `faltan_para_encender` hasta que quede vacío.
3. Definir `fecha_inicio_contabilizacion`. Los documentos anteriores no generan póliza, y lo anterior se registra con una póliza de saldos iniciales manual que hace contabilidad (el ERP no la inventa).
4. Correr `diagnosticar_finanzas` sobre una copia fresca y resolver los hallazgos CRÍTICO de la sección 4.
5. Probar en la copia: encender, emitir una factura, cobrarla, una nota y cancelar cada una; revisar balanza, auxiliar y libro diario.
6. Con autorización escrita, encender en producción (`PATCH /parametros-contabilidad/{id}/` con `contabilizacion_automatica: true`).

## 4. Propuesta de regularización por hallazgo

Primero se corre el diagnóstico sobre una copia fresca para tener la lista exacta (ids, folios, importes). Lo que sigue es el tratamiento propuesto; cada punto requiere el visto bueno de contabilidad.

### POL-000008: contabilizada con 100.00 contra 99.99

- **Causa:** `validar_suma_cero` toleraba 0.01. Además `registrar-pendiente-cobro/` y las notas aceptan `total` a ±0.01 de `subtotal − descuento + impuestos` (#1537), y el ingreso se calculaba con el subtotal. Corregido: la captura manual exige cuadre exacto, el ingreso y Devoluciones absorben el centavo, y `cuadre_correcto` es exacto.
- **Efecto:** la balanza total no cuadra por 0.01.
- **Tratamiento propuesto:** no se edita ni se borra. Se cancela con su contrapóliza (`POST /polizas/{id}/cancelar/` con motivo), que invierte sus renglones tal cual, así que el par neto es cero y cuadra. Después contabilidad captura la póliza correcta, que ya debe cuadrar al centavo, y decide en qué cuenta va el centavo.
  - Si la póliza es de un documento (`origen_tipo`), el documento conserva su póliza cancelada y la correcta queda como póliza manual que lo cita en la referencia. Cancelar después el documento no duplica la contrapóliza.
  - Una póliza de ajuste por 0.01 **no** resuelve la balanza: tendría que estar descuadrada y ya no se permite.

### 20 renglones de póliza sin póliza

- **Causa:** `PolizaDetalle.poliza` era `SET_NULL`; al borrar una póliza sus renglones quedaban sueltos. Hoy es `CASCADE` y solo se borra una póliza en Borrador (#1562).
- **Efecto:** ninguno en los reportes, que leen renglones a través de su póliza.
- **Tratamiento propuesto:** conservarlos como rastro. El diagnóstico los lista con su cuenta, importes y referencia para que contabilidad confirme que eran de pólizas en Borrador. Si alguno tuviera importe que debió contabilizarse, se captura una póliza manual nueva; no se reasignan ni se borran.

### 6 cobros con folio vacío

- **Causa:** desde #644/#662 el folio se asigna al aplicar el cobro y sin serie COBROS no se aplica. Un cobro en Borrador sin folio es correcto. Un cobro aplicado sin folio viene de antes de esas correcciones o de una carga directa.
- **Efecto:** se identifican por id; el folio del REP lo pone Facturama y no depende del folio interno del cobro.
- **Tratamiento propuesto:** que el diagnóstico diga cuántos de los 6 están aplicados. Si contabilidad quiere folio en ellos, se asigna el siguiente de la serie COBROS con un evento de auditoría, sabiendo que quedará fuera de orden cronológico. Si no, se dejan así. No se reescriben folios existentes.

### Facturas canceladas con cobros o REP vigentes (caso F-00119)

- **Causa:** la regla anterior lo permitía (saldo a favor implícito). Corregido: cancelar la factura responde 400 hasta cancelar REP, cobros y notas.
- **Efecto en los casos viejos:** REP vigente ligado a una factura cancelada, Clientes con saldo acreedor sin documento, CxC cancelada con saldo.
- **Tratamiento propuesto, por caso:**
  1. Cancelar el REP ante el SAT («Cancelar REP» en el cobro).
  2. Cancelar el cobro: su contrapóliza revierte Banco/Clientes. La CxC cancelada no cambia de saldo (#574/#603).
  3. Registrar el dinero recibido según decida contabilidad: devolución, cobro aplicado a una factura nueva o anticipo del cliente con su CFDI. El ERP no lo convierte solo en saldo a favor. Los motivos de cancelación 01 y 04 siguen sin estar disponibles.
- El caso F-00119/COB-00034 de la auditoría se hizo en la copia `erp_finanzas_qa`, no en la base remota. El diagnóstico dirá si en la remota hay casos iguales.

### Notas de crédito duplicadas (caso de la auditoría)

- **Corregido:** `Idempotency-Key`, candado y validación del folio, UUID repetido detectado sin `500`.
- **Casos viejos:** `notas_folio_repetido`, `uuid_repetidos` y `notas_emitidas_sin_cfdi` los listan.
- **Tratamiento propuesto:** la nota sin CFDI se resuelve con `conciliar-cfdi/` (libera la reserva). Después se cancela con `cancelar/`, que devuelve su importe a la CxC una sola vez y genera la contrapóliza. Si la CxC quedó con un saldo distinto del esperado, `regularizar_saldos_cxc` lo muestra y se corrige con autorización.

### Notas canceladas con CFDI vigente

`POST /notas-credito/{id}/cancelar/` con `motivo_sat` cancela solo el CFDI ante el SAT, sin volver a mover la CxC ni la póliza, y deja el evento `CANCELAR_CFDI`.

### CxC canceladas con saldo

Es el comportamiento acordado (#574/#603): la CxC de una factura cancelada conserva el saldo que tenía (el diagnóstico las lista como INFO). Si contabilidad prefiere saldo cero al cancelar, se cambia la regla en el código; no se corrigen datos uno por uno.

## 5. Configuración pendiente que no es contable

- **Serie de notas de crédito.** La nota toma folio de la serie de la sucursal solo si su `tipo_documento` es de nota de crédito (`Nota de Crédito`, `NOTA_CREDITO`, `NotaCredito`…). Para saber por qué la serie C no se usaba:

  ```sql
  SELECT id_serie_folio, sucursal_id, serie, tipo_documento, folio_actual, activo
  FROM series_folios WHERE upper(serie) = 'C';
  ```

  Si su `tipo_documento` es de nota de crédito (sin distinguir mayúsculas), se usará al desplegar. Una abreviatura como `NC` o `C` no se toma como inequívoca. Si es otro tipo, se cambia a `NOTA_CREDITO` **solo** si contabilidad confirma que la C es la de notas. Los folios ya capturados no cambian, y un folio de la serie que ya tenga otra nota se salta.
- **REP.** No lleva serie interna: su folio lo asigna Facturama.
- **`empresa_sat_config` vacía.** Ningún código la lee desde EC-679/EC-685: el emisor (RFC, régimen, CSD) sale de la cuenta de Facturama y el lugar de expedición es el CP de la sucursal. Llenarla sirve solo de referencia; el ERP no vigila el vencimiento del CSD.
- **Roles.** Solo existe «Contabilidad»: facturación, cobranza y pólizas no se separan por permisos. Es decisión del negocio.
