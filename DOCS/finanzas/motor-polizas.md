# Motor de pólizas

Genera la póliza de un documento y la cancela con una contrapóliza.

## Generar

`PolizaMotorService.generar(...)` en `finanzas/services/poliza_motor_service.py`.

- Cada documento manda sus líneas con conceptos contables (`ConceptoContable`). El motor busca la cuenta de cada concepto en `ConfiguracionContable`.
- No genera nada (regresa `None`) si `ParametrosContabilidad.contabilizacion_automatica` está apagada o si el documento es anterior a `fecha_inicio_contabilizacion`.
- Un documento tiene una sola póliza. Si ya existe, regresa esa (`uq_poliza_origen` sobre `origen_tipo` + `origen_id`).
- La póliza nace **Contabilizada** y no se edita.
- Si falta alguna cuenta, falla y lista todos los conceptos faltantes juntos. No queda nada guardado.
- Si cargos y abonos no cuadran, falla y no guarda. Factura de venta, nota de crédito y cobro cuadran al centavo por construcción: el ingreso o Devoluciones se queda con el centavo de redondeo (auditoría 14 dic 2026, POL-000008 quedó contabilizada con 100.00 contra 99.99). El motor todavía acepta 0.01 de diferencia por los documentos de CxP y bancos que la arrastran; `contabilizar/` y `validar-cuadre/` de una póliza capturada a mano exigen cuadre exacto, y `cuadre_correcto` (póliza, previsualización y balanza) es `cargos == abonos`.
- Los renglones en ceros se omiten.
- Costo por póliza: 1 consulta para las cuentas, 1 para el centro de costo, el folio y 1 `bulk_create`.

## Cancelar

`PolizaService.cancelar(poliza, usuario)`.

| Póliza | Qué pasa |
|---|---|
| Borrador | Pasa a Cancelada. No genera contrapóliza. |
| Contabilizada | Se crea la contrapóliza y la original pasa a Cancelada. |
| Cancelada | No hace nada. Regresa la contrapóliza que ya existe. |

La contrapóliza invierte cargos y abonos, copia las FK del documento, lleva la fecha de hoy y queda ligada con `poliza_reversa_de`.

API: `POST /api/v1/finanzas/polizas/{id}/cancelar/` responde la póliza original con `contrapoliza_id`.

## Listado

`GET /polizas/` lee todas las líneas en una consulta (`prefetch_related`). Los totales se calculan en memoria. Las consultas no crecen con el número de pólizas.

## Factura de venta

`FacturaPolizaService` (`finanzas/services/factura_poliza_service.py`). `registrar-pendiente-cobro` la llama al crear la factura.

| Cuenta (concepto) | Cargo | Abono |
|---|---|---|
| Clientes | total | |
| Ingresos por ventas | | total - impuestos (= subtotal - descuento; se queda con el centavo de redondeo) |
| IVA trasladado | | impuestos |

- Fecha de la póliza = `fecha_emision` de la factura.
- Con la contabilización apagada la respuesta trae `poliza: null` y la factura se registra igual.
- Ya no exige un centro de costo activo ni usa "la primera cuenta por tipo": las cuentas salen de `ConfiguracionContable`.
- `GET /facturas/{id}/previsualizar-poliza/` muestra el asiento sin guardarlo, aunque el interruptor esté apagado.

## Cobro y pago

`CobroPolizaService` y `PagoPolizaService`. Se generan al aplicar el documento, en la misma transacción.

| Documento | Cargo | Abono | Fecha |
|---|---|---|---|
| Cobro (tipo Ingreso) | Banco | Clientes | `fecha_cobro` |
| Pago (tipo Egreso) | Proveedores | Banco | `fecha_pago` |

- **Banco:** la cuenta contable de la cuenta bancaria (`CuentaBancaria.cuenta_contable`); si no tiene, el concepto Bancos. Si ninguna existe, el cobro o pago responde 400 y no se guarda.
- **Sucursal:** Cobro y Pago no tienen. Se toma la de la factura de la primera CxC o CxP; si no, la del usuario; si no, la primera activa de la empresa.
- **Cancelar** un cobro o pago aplicado (por `/cancelar/`, `PATCH estatus` o `DELETE`) crea la contrapóliza y deja la original Cancelada. Un Borrador no genera nada. Sin póliza del documento, no hace nada.
- **Límite:** no hay conversión de moneda. Una cuenta bancaria en moneda distinta de la base se asienta al mismo importe.

## Nota de crédito, factura de proveedor y movimiento bancario

| Documento | Cargo | Abono | Fecha | Tipo |
|---|---|---|---|---|
| Nota de crédito (Emitida) | Devoluciones y rebajas (total - IVA) + IVA trasladado | Clientes (total) | `fecha_emision` | Diario |
| Factura de proveedor (Registrada) | Compras/inventario (subtotal - descuento) + IVA acreditable | Proveedores (total) | `fecha_emision` | Diario |
| Movimiento bancario, retiro | Contrapartida | Banco | `fecha` | Egreso |
| Movimiento bancario, depósito | Banco | Contrapartida | `fecha` | Ingreso |

- **Nota de crédito:** se genera al emitirla. Cancelar una nota Emitida crea la contrapóliza; una en Borrador no genera nada.
  - Con Facturama, se genera después del timbre o de un timbrado sin confirmar. Si Facturama la rechaza, la nota se cancela o vuelve a Borrador sin póliza ni contrapóliza (#723).
  - Se genera con la fila de la nota bloqueada y releyendo que siga Emitida: una cancelación al mismo tiempo encuentra la póliza y genera su contrapóliza, o la póliza ya no se genera. Un reintento con la misma `Idempotency-Key` no la genera mientras la petición original sigue esperando a Facturama (auditoría 14 dic 2026).
  - `conciliar-cfdi/` la genera si la nota resulta timbrada y no la tenía (la emisión se interrumpió esperando a Facturama).
- **Factura de proveedor:** se genera al quedar Registrada (al crearla así o al pasar de Borrador). Compras va al concepto `ComprasInventario`; si contabilidad decide gasto, se reconfigura ese concepto.
- **Movimiento bancario:** solo los manuales (sin cobro ni pago; esos salen en su documento). La contrapartida es `cuenta_contable_contrapartida` del movimiento o, si no trae, el concepto `ContrapartidaMovimientoCargo` / `ContrapartidaMovimientoAbono`. Cancelarlo crea la contrapóliza.
- **Sucursal:** la de la factura (nota y factura de proveedor); en el movimiento, la del usuario o la primera activa de la empresa.
- Con la contabilización apagada ninguno genera póliza. Sin cuenta configurada el documento responde 400 y no se guarda.

## Cancelar una factura de venta

`POST /api/v1/finanzas/facturas/{id}/cancelar/` con `motivo` y, si está timbrada, `motivo_sat` (detalle en `DOCS/api/DOCUMENTACION_API.md`, «Cancelar» de Facturama). Responde la factura con `contrapoliza_id`.

| Factura | Qué pasa |
|---|---|
| Emitida | Pasa a Cancelada, su CxC a Cancelada y se crea la contrapóliza, fechada hoy. |
| Borrador | Pasa a Cancelada. No hay CxC ni póliza. |
| Cancelada | No hace nada. No duplica la contrapóliza. |

- **Con documentos vigentes que dependen de ella responde 400** (`estatus`, auditoría 14 dic 2026, caso F-00119): REP timbrado o sin confirmar, cobros aplicados y notas de crédito Emitidas o con su CFDI de egreso vigente. El mensaje lista los pasos en el orden del SAT: cancelar el REP, cancelar los cobros (su importe regresa a la CxC y se genera su contrapóliza), cancelar las notas (también su CFDI) y al final la factura.
- **El ERP no convierte lo cobrado en saldo a favor.** Antes la factura se cancelaba con el cobro aplicado y el importe quedaba en Clientes sin documento. Qué hacer con el dinero (devolverlo, aplicarlo a la factura que sustituya o registrarlo como anticipo) es decisión de contabilidad; ver `DOCS/finanzas/plan-polizas-checklist.md`, «Preguntas abiertas».
- Después de cancelar no se puede cobrar la factura, el pedido puede volver a facturarse y la alerta de mora la excluye.
- Con la contabilización apagada cancela sin póliza.
- Con CFDI, primero se cancela ante el SAT con Facturama y solo con `canceled` se cancela en el ERP (EC-806). Con la cancelación esperando al receptor responde `400 cancelacion_pendiente` y la factura no cambia.
