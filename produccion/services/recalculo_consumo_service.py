from collections import defaultdict

from nucleo.middleware import ip_auditoria
from decimal import Decimal, ROUND_HALF_UP

from django.db import models, transaction
from django.db.models import Sum
from rest_framework.exceptions import ValidationError

from auditoria.models import AuditoriaEvento
from catalogo.models import Producto, ProductoVariante
from inventarios.services import costeo
from inventarios.models import Existencia, MovimientoInventario, MovimientoInventarioDetalle, TipoMovimiento
from produccion.models import ConsumoProduccion, ConsumoProduccionDetalle, OrdenProduccion
from produccion.services.consumo_resumen import resumen_consumos
from produccion.services.orden_produccion_service import OrdenProduccionService

QTY_PRECISION = Decimal("0.0001")
ESTATUS_CERRADOS = (
    OrdenProduccion.EstatusOrdenProduccion.COMPLETADO,
    OrdenProduccion.EstatusOrdenProduccion.CANCELADO,
)


class RecalculoConsumoTelaService:
    """Ajusta el consumo de tela de una OP a lo realmente usado en corte.

    No edita el consumo original: registra la diferencia como un
    ``ConsumoProduccion`` nuevo (cantidad con signo) y un ``MovimientoInventario``
    de ajuste ligado a la OP. Sin pólizas: ningún servicio de ``finanzas``
    nace de movimientos de inventario y estos van a costo 0.
    """

    @staticmethod
    def _q(value):
        return Decimal(str(value)).quantize(QTY_PRECISION, rounding=ROUND_HALF_UP)

    @staticmethod
    def _nombre(producto, variante=None):
        if variante is None:
            return producto.nombre
        return ProductoVariante.nombre_material_de(producto.nombre, variante.color.nombre)

    @staticmethod
    def _tomado_por_existencia(op, producto_ids):
        """``{producto_id: [[existencia, cantidad], ...]}``: lo que la OP todavía tiene
        tomado de cada existencia ``(variante, almacén, ubicación)``, de la salida más
        reciente a la más antigua (#1940).

        Sale de los movimientos de la OP: lo neto de cada existencia (salidas menos
        entradas) se asigna a sus salidas más antiguas, porque lo regresado cuenta
        contra las últimas. Los movimientos anteriores a EC-821 no traen almacén: es
        el de su ubicación. Sin ninguno de los dos no se sabe la existencia y no cuenta."""
        salidas, neto = [], defaultdict(Decimal)
        for prod, var, almacen, origen, alm_origen, destino, alm_destino, tipo, cantidad in (
            MovimientoInventarioDetalle.objects.filter(
                movimiento_inventario__op=op,
                movimiento_inventario__recepcion__isnull=True,
                movimiento_inventario__transferencia__isnull=True,
                movimiento_inventario__tipo_movimiento__in=[TipoMovimiento.SALIDA, TipoMovimiento.ENTRADA],
                producto_id__in=producto_ids,
            ).order_by("id").values_list(
                "producto_id", "producto_variante_id", "almacen_id",
                "ubicacion_origen_id", "ubicacion_origen__almacen_id",
                "ubicacion_destino_id", "ubicacion_destino__almacen_id",
                "movimiento_inventario__tipo_movimiento", "cantidad",
            )
        ):
            cantidad = Decimal(str(cantidad or 0))
            if tipo == TipoMovimiento.SALIDA:
                existencia = (var, almacen or alm_origen, origen)
                salidas.append((prod, existencia, cantidad))
                neto[(prod, existencia)] += cantidad
            else:
                neto[(prod, (var, almacen or alm_destino, destino))] -= cantidad
        tomado = defaultdict(list)
        for prod, existencia, cantidad in salidas:
            queda = min(cantidad, max(neto[(prod, existencia)], Decimal("0")))
            neto[(prod, existencia)] -= queda
            if queda > 0 and existencia[1]:
                tomado[prod].insert(0, [existencia, queda])
        return tomado

    @staticmethod
    def _repartir_sobrante(tomado, consumo_color, cantidad, variante=None):
        """Reparte ``cantidad`` entre las existencias de ``tomado`` (lista de un
        material de ``_tomado_por_existencia``), de la última salida a la primera y sin
        pasar de lo tomado de cada una: ``({existencia: cantidad}, faltante)``.

        Con color (``variante``), solo existencias de esa variante. Sin color, de cada
        variante solo lo que no consumen los renglones con ese color. ``tomado`` y
        ``consumo_color`` (``{variante_id: cantidad}``) son el saldo que comparten los
        renglones del material en un recálculo: se descuentan aquí."""
        reparto = defaultdict(Decimal)
        libre = defaultdict(Decimal)
        for (var, _almacen, _ubicacion), queda in tomado:
            libre[var] += queda
        for var, consumido in consumo_color.items():
            libre[var] -= consumido
        falta = cantidad
        for renglon in tomado:
            existencia, queda = renglon
            var = existencia[0]
            if variante is not None:
                regresa = min(queda, falta) if var == variante.pk else Decimal("0")
            else:
                regresa = min(queda, falta, max(libre[var], Decimal("0")))
                libre[var] -= regresa
            if regresa <= 0:
                continue
            renglon[1] -= regresa
            reparto[existencia] += regresa
            falta -= regresa
        if variante is not None:
            consumo_color[variante.pk] -= cantidad - falta
        return reparto, falta

    @staticmethod
    def _devolver(producto, cantidad, tomado, consumo_color, variante=None):
        """Regresa ``cantidad`` a las existencias de las que salió (#1940). La que ya no
        exista se vuelve a crear, como al cancelar la OP; nunca va a otra."""
        reparto, falta = RecalculoConsumoTelaService._repartir_sobrante(tomado, consumo_color, cantidad, variante)
        if falta > 0:
            raise ValidationError({"inventario": (
                f"No hay existencia de {RecalculoConsumoTelaService._nombre(producto, variante)} "
                "donde regresar el sobrante."
            )})
        # La variante ya dice el producto; sin ella, la existencia es del producto.
        de_material = models.Q(producto_variante_id__in={e[0] for e in reparto} - {None})
        if any(e[0] is None for e in reparto):
            de_material |= models.Q(producto_id=producto.pk, producto_variante__isnull=True)
        existencias = {}
        for fila in OrdenProduccionService._bloquear_existencias(
            de_material & models.Q(almacen_id__in={e[1] for e in reparto}, variante_produccion__isnull=True)
        ):
            existencias.setdefault((fila.producto_variante_id, fila.almacen_id, fila.ubicacion_id), fila)

        renglones = []
        for llave, regresa in reparto.items():
            var, almacen_id, ubicacion_id = llave
            existencia = existencias.get(llave) or Existencia(
                producto_id=producto.pk, producto_variante_id=var, almacen_id=almacen_id,
                ubicacion_id=ubicacion_id, stock=0, cantidad=Decimal("0"),
            )
            antes = RecalculoConsumoTelaService._q(existencia.cantidad)
            existencia.cantidad = antes + regresa
            existencia.stock = max(int(existencia.cantidad), 0)
            if existencia.pk is None:
                existencia.save()
            else:
                existencia.save(update_fields=["cantidad", "stock", "fecha_actualizacion"])
            renglones.append({
                "producto": producto,
                "producto_id": producto.pk,
                "producto_variante_id": var,
                "almacen_id": almacen_id,
                "ubicacion_id": ubicacion_id,
                "cantidad_before": antes,
                "cantidad_after": existencia.cantidad,
                "cantidad_consumida": -regresa,
            })
        return renglones

    @staticmethod
    @transaction.atomic
    def recalcular(op_id, empresa, cantidad_real, productos, user, request=None):
        """Escala el consumo de la OP a las piezas realmente cortadas.

        ``cantidad_real``: piezas reales (>= las planeadas de la OP).
        ``productos``: ids de las telas a recalcular (el catálogo no las
        distingue; las elige el usuario). Los demás insumos no se tocan. Cada
        color de una tela elegida (``producto_variante`` del consumo) se recalcula
        por separado con el mismo factor, contra la existencia de ese color."""
        op = OrdenProduccion.objects.select_for_update().filter(pk=op_id, empresa=empresa).first()
        if op is None:
            return None
        if op.estatus_op in ESTATUS_CERRADOS:
            raise ValidationError({"op": f"La OP está {op.get_estatus_op_display().lower()}: no se puede recalcular."})

        planeadas = RecalculoConsumoTelaService._q(
            op.orden_produccion_detalle.filter(activo=True).aggregate(t=Sum("cantidad"))["t"] or 0
        )
        real = RecalculoConsumoTelaService._q(cantidad_real)
        if planeadas <= 0:
            raise ValidationError({"op": "La OP no tiene piezas planeadas."})
        if real < planeadas:
            raise ValidationError({
                "cantidad_real_corte": f"Lo real ({real}) no puede ser menor a lo planeado ({planeadas}): "
                "si se cortaron menos piezas, ajusta la OP."
            })
        factor = real / planeadas

        base = ConsumoProduccionDetalle.objects.filter(consumo_produccion__op=op)
        ids = set(base.values_list("producto_id", flat=True))
        ajenos = set(productos) - ids
        if ajenos:
            raise ValidationError({"productos": f"No forman parte del consumo de la OP: {sorted(ajenos)}."})
        ids &= set(productos)
        if not ids:
            raise ValidationError({"productos": "La OP no tiene consumos que recalcular."})

        # Planeado = cantidad del material en el consumo inicial de la OP (0 si
        # no está); actual = suma de todos sus renglones. Misma regla que
        # ``consumos_resumen`` del detalle (EC-880). Material = producto + color.
        materiales = sorted(
            (d for d in resumen_consumos(base) if d["producto_id"] in ids),
            # Con color primero, como el alta de la OP: el renglón sin color puede
            # tomar de cualquier variante y dejaría sin existencia a un color (#1937).
            key=lambda d: (d["producto_id"], d["producto_variante_id"] is None, d["producto_variante_id"] or 0),
        )
        telas = Producto.objects.in_bulk(ids)
        variantes = ProductoVariante.objects.select_related("color").in_bulk(
            {d["producto_variante_id"] for d in materiales} - {None}
        )
        # Sin planeado (no está en el consumo inicial) el objetivo sería 0 y se
        # devolvería al inventario todo lo consumido: se rechaza, no se omite.
        sin_planeado = [d for d in materiales if d["planeado"] == 0]
        if sin_planeado:
            nombres = ", ".join(
                f"{RecalculoConsumoTelaService._nombre(telas[d['producto_id']], variantes.get(d['producto_variante_id']))}"
                f" ({d['producto_id']})"
                for d in sin_planeado
            )
            raise ValidationError({
                "productos": f"Sin consumo planeado en la OP, no se pueden recalcular: {nombres}."
            })

        movimientos_salida, movimientos_entrada = [], []
        # Saldo por material que comparten sus renglones con y sin color.
        consumo_color = defaultdict(lambda: defaultdict(Decimal))
        for dato in materiales:
            if dato["producto_variante_id"] is not None:
                consumo_color[dato["producto_id"]][dato["producto_variante_id"]] = dato["actual"]
        cambian = []
        for dato in materiales:
            producto = telas[dato["producto_id"]]
            variante = variantes.get(dato["producto_variante_id"])
            planeado = RecalculoConsumoTelaService._q(dato["planeado"])
            actual = RecalculoConsumoTelaService._q(dato["actual"])
            objetivo = RecalculoConsumoTelaService._q(planeado * factor)
            delta = objetivo - actual
            if delta != 0:
                cambian.append((producto, variante, delta, actual, objetivo))
        suben = {p.pk for p, _v, delta, _a, _o in cambian if delta > 0}
        bajan = {p.pk for p, _v, delta, _a, _o in cambian if delta < 0}
        tomado = RecalculoConsumoTelaService._tomado_por_existencia(op, bajan) if bajan else {}
        if len(cambian) > 1:
            # Cada renglón bloquea sus existencias por id, pero uno tras otro no quedarían
            # en orden: se bloquean todas antes de mover la primera.
            OrdenProduccionService._bloquear_existencias(
                models.Q(almacen__empresa_id=op.empresa_id, almacen__sucursal_id=op.sucursal_id)
                & (models.Q(producto_id__in=suben) | models.Q(producto_variante__producto_id__in=suben))
                | models.Q(almacen_id__in={e[1] for lotes in tomado.values() for e, _q in lotes})
                & (models.Q(producto_id__in=bajan) | models.Q(producto_variante__producto_id__in=bajan))
            )
        resumen = []
        for producto, variante, delta, actual, objetivo in cambian:
            if delta > 0:
                consumos = OrdenProduccionService._discount_existencias(
                    [{"producto": producto, "variante": variante, "cantidad": delta}], op.empresa, op.sucursal
                )
                movimientos_salida.extend(consumos)
            else:
                movimientos_entrada.extend(RecalculoConsumoTelaService._devolver(
                    producto, -delta, tomado[producto.pk], consumo_color[producto.pk], variante
                ))
            resumen.append((producto, variante, delta, actual, objetivo))

        if not resumen:
            return {"op": op, "consumo_produccion": None, "movimientos": [], "cambios": []}

        consumo = ConsumoProduccion.objects.create(op=op)
        ConsumoProduccionDetalle.objects.bulk_create([
            ConsumoProduccionDetalle(consumo_produccion=consumo, producto=p, producto_variante=v, cantidad=d)
            for p, v, d, _a, _r in resumen
        ])

        movimientos = []
        for tipo, items in ((TipoMovimiento.SALIDA, movimientos_salida), (TipoMovimiento.ENTRADA, movimientos_entrada)):
            if not items:
                continue
            mov = MovimientoInventario.objects.create(
                empresa=op.empresa, sucursal=op.sucursal, pedido=op.pedido, tipo_movimiento=tipo,
                usuario=user, op=op, observaciones=f"Recálculo de consumo por piezas reales OP {op.folio_op}",
            )
            detalles = MovimientoInventarioDetalle.objects.bulk_create([
                MovimientoInventarioDetalle(
                    movimiento_inventario=mov, producto_id=i["producto_id"],
                    producto_variante_id=i["producto_variante_id"],
                    ubicacion_origen_id=i["ubicacion_id"] if tipo == TipoMovimiento.SALIDA else None,
                    ubicacion_destino_id=i["ubicacion_id"] if tipo == TipoMovimiento.ENTRADA else None,
                    # El almacén de la existencia movida, como en ventas (EC-821).
                    almacen_id=i["almacen_id"],
                    cantidad=abs(i["cantidad_consumida"]), costo_unitario=Decimal("0"),
                    cantidad_antes=i["cantidad_before"], cantidad_despues=i["cantidad_after"],
                )
                for i in items
            ])
            signo = -1 if tipo == TipoMovimiento.SALIDA else 1
            costeo.costear(op.empresa_id, [(d, signo * d.cantidad, None) for d in detalles], costeo.Origen.CONSUMO_OP)
            movimientos.append(mov)

        cambios = [
            {"producto_id": p.pk, "producto_variante_id": v.pk if v is not None else None,
             "consumido_antes": str(a), "consumido_despues": str(r), "delta": str(d)}
            for p, v, d, a, r in resumen
        ]
        ip = ua = None
        if request is not None:
            ip = ip_auditoria(request)
            ua = request.META.get("HTTP_USER_AGENT")
        AuditoriaEvento.objects.create(
            empresa=op.empresa, usuario=user if getattr(user, "pk", None) else None,
            modulo="produccion", accion="RECALCULO_CONSUMO_TELA", tabla="consumos_produccion",
            id_registro=str(op.op_id), antes_json={"op_id": op.op_id, "folio_op": op.folio_op},
            despues_json={"op_id": op.op_id, "folio_op": op.folio_op, "cambios": cambios},
            ip=ip, user_agent=ua,
        )
        return {"op": op, "consumo_produccion": consumo, "movimientos": movimientos, "cambios": cambios}
