from collections import defaultdict

from nucleo.middleware import ip_auditoria
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import models, transaction
from rest_framework.exceptions import ValidationError

from auditoria.models import AuditoriaEvento
from catalogo.models import ProductoVariante
from catalogo.tallas import ordenar_tallas
from inventarios.services import costeo
from inventarios.models import Existencia, MovimientoInventario, MovimientoInventarioDetalle, TipoMovimiento
from produccion.models import (
    BomDetalle,
    ConsumoProduccion,
    ConsumoProduccionDetalle,
    OrdenProduccion,
    OrdenProduccionDetalle,
    OrdenProduccionPedido,
)
from produccion.services.consumo_resumen import unidad_del_material
from produccion.utils.folios import generate_op_folio


QTY_PRECISION = Decimal("0.0001")

class OrdenProduccionService:

    @staticmethod
    def _to_decimal(value):
        return Decimal(str(value or 0)).quantize(QTY_PRECISION, rounding=ROUND_HALF_UP)

    @staticmethod
    def _cantidad_requerida(cantidad_op, bom_det):
        """Insumo que consume un renglón de la OP para un renglón del BOM:
        ``piezas × cantidad del BOM × (1 + desperdicio/100)`` a 4 decimales
        (``ROUND_HALF_UP``). Única fórmula del consumo real
        (``_build_consumption_plan``) y de ``habilitacion_con_desperdicio`` del
        detalle de la OP (EC-880), para que ambos totales cuadren."""
        cantidad_op = OrdenProduccionService._to_decimal(cantidad_op)
        cantidad_base = OrdenProduccionService._to_decimal(bom_det.cantidad)
        desperdicio = OrdenProduccionService._to_decimal(bom_det.desperdicio or 0)
        factor_desperdicio = Decimal("1") + (desperdicio / Decimal("100"))
        return (cantidad_op * cantidad_base * factor_desperdicio).quantize(QTY_PRECISION, rounding=ROUND_HALF_UP)

    @staticmethod
    def _nombre_material(producto, variante=None):
        """Material para los mensajes: el producto y, si el BOM pide color, su SKU."""
        return f"{producto.nombre} ({variante.sku})" if variante is not None else producto.nombre

    @staticmethod
    def _build_consumption_plan(op_rows, empresa):
        # Consolidamos el consumo por material para validar y descontar inventario
        # una sola vez por material: el producto componente y, si el BOM lo pide,
        # su color (``componente_variante``). Dos colores son dos materiales.
        plan = {}

        for idx, row in enumerate(op_rows, start=1):
            producto_variante = row.get("producto_variante")
            variante_produccion = row.get("variante_produccion")
            bom = row.get("bom")
            cantidad_op = OrdenProduccionService._to_decimal(row.get("cantidad"))

            if not producto_variante and not variante_produccion:
                raise ValidationError(
                    {"orden_produccion_detalle": f"Detalle #{idx}: producto_variante o variante_produccion es requerido."}
                )
            if not bom:
                raise ValidationError(
                    {"orden_produccion_detalle": f"Detalle #{idx}: no se resolvió un BOM válido."}
                )
            if bom.empresa_id != empresa.pk:
                raise ValidationError(
                    {"orden_produccion_detalle": f"Detalle #{idx}: el BOM no pertenece a la empresa actual."}
                )
            if variante_produccion is not None:
                if bom.variante_produccion_id != variante_produccion.pk:
                    raise ValidationError(
                        {"orden_produccion_detalle": f"Detalle #{idx}: el BOM no corresponde a la variante_produccion enviada."}
                    )
            elif bom.producto_variante_id and bom.producto_variante_id != producto_variante.pk:
                raise ValidationError(
                    {"orden_produccion_detalle": f"Detalle #{idx}: el BOM no corresponde al producto_variante enviado."}
                )

            bom_detalles = list(
                bom.materia_prima_detalle.filter(activo=True).select_related("componente", "componente_variante")
            )
            if not bom_detalles:
                raise ValidationError(
                    {"orden_produccion_detalle": f"Detalle #{idx}: la lista de materiales no contiene insumos activos."}
                )

            for bom_det in bom_detalles:
                componente = bom_det.componente
                if not componente:
                    raise ValidationError(
                        {"orden_produccion_detalle": f"Detalle #{idx}: existe un insumo sin producto en el BOM."}
                    )

                variante = bom_det.componente_variante
                if variante is not None and variante.producto_id != componente.pk:
                    raise ValidationError(
                        {"orden_produccion_detalle": f"Detalle #{idx}: la variante {variante.sku} del BOM no es del material {componente.nombre}."}
                    )

                cantidad_base = OrdenProduccionService._to_decimal(bom_det.cantidad)
                if cantidad_base <= 0:
                    raise ValidationError(
                        {"orden_produccion_detalle": f"Detalle #{idx}: el insumo {OrdenProduccionService._nombre_material(componente, variante)} tiene cantidad inválida en el BOM."}
                    )

                cantidad_requerida = OrdenProduccionService._cantidad_requerida(cantidad_op, bom_det)

                llave = (componente.pk, bom_det.componente_variante_id)
                if llave not in plan:
                    plan[llave] = {
                        "producto": componente,
                        # ``None``: cualquier existencia del componente (producto o variantes).
                        "variante": variante,
                        "cantidad": Decimal("0.0000"),
                    }
                plan[llave]["cantidad"] += cantidad_requerida

        # Primero los materiales con color: esa existencia es solo suya. Los sin color
        # toman después de lo que quede (del producto o de cualquiera de sus variantes).
        # Sin colores en el BOM, el orden es el de siempre (``sorted`` es estable).
        return sorted(plan.values(), key=lambda item: item["variante"] is None)

    @staticmethod
    def _bloquear_existencias(filtro):
        """Existencias de ``filtro`` bloqueadas en orden de id. El alta, el recálculo y
        la cancelación de la OP bloquean todas las suyas así, en una consulta y antes de
        mover alguna: con órdenes distintos se bloquearían entre sí. Solo
        ``existencias`` (``of``): bloquear también el almacén haría esperar al
        movimiento de otra petición, que lo referencia."""
        return list(Existencia.objects.select_for_update(of=("self",)).filter(filtro).order_by("id"))

    @staticmethod
    def _discount_existencias(plan, empresa, sucursal):
        consumos = []

        # Variantes de los materiales sin color: también cuentan como su existencia.
        variantes_de = defaultdict(set)
        for pk, producto_id in ProductoVariante.objects.filter(
            producto_id__in={item["producto"].pk for item in plan if item.get("variante") is None}
        ).values_list("pk", "producto_id"):
            variantes_de[producto_id].add(pk)
        materiales = models.Q(pk__in=[])
        for item in plan:
            if item.get("variante") is not None:
                materiales |= models.Q(producto_variante_id=item["variante"].pk)
            else:
                materiales |= models.Q(producto_id=item["producto"].pk)
                materiales |= models.Q(producto_variante_id__in=variantes_de[item["producto"].pk])
        bloqueadas = OrdenProduccionService._bloquear_existencias(
            models.Q(almacen__empresa_id=empresa.pk, almacen__sucursal_id=sucursal.pk) & materiales
        )

        for item in plan:
            producto = item["producto"]
            variante = item.get("variante")
            cantidad_requerida = item["cantidad"].quantize(QTY_PRECISION, rounding=ROUND_HALF_UP)
            if variante is not None:
                # El BOM pide un color: solo la existencia de esa variante.
                existencias = [ex for ex in bloqueadas if ex.producto_variante_id == variante.pk]
            else:
                existencias = [
                    ex for ex in bloqueadas
                    if ex.producto_id == producto.pk or ex.producto_variante_id in variantes_de[producto.pk]
                ]
            # Se consume primero la más grande (con lo que dejaron los materiales anteriores).
            existencias.sort(key=lambda ex: (-ex.cantidad, ex.pk))

            disponible = sum(
                (OrdenProduccionService._to_decimal(ex.cantidad) for ex in existencias),
                Decimal("0.0000"),
            )
            if disponible < cantidad_requerida:
                raise ValidationError(
                    {
                        "inventario": (
                            f"Existencia insuficiente para {OrdenProduccionService._nombre_material(producto, variante)}. "
                            f"Requerido: {cantidad_requerida}, disponible: {disponible}."
                        )
                    }
                )

            restante = cantidad_requerida
            for existencia in existencias:
                if restante <= 0:
                    break

                cantidad_actual = OrdenProduccionService._to_decimal(existencia.cantidad)
                if cantidad_actual <= 0:
                    continue

                cantidad_consumida = min(cantidad_actual, restante).quantize(
                    QTY_PRECISION, rounding=ROUND_HALF_UP
                )
                cantidad_nueva = (cantidad_actual - cantidad_consumida).quantize(
                    QTY_PRECISION, rounding=ROUND_HALF_UP
                )

                existencia.cantidad = cantidad_nueva
                existencia.stock = max(int(cantidad_nueva), 0)
                existencia.save(update_fields=["cantidad", "stock", "fecha_actualizacion"])

                consumos.append(
                    {
                        "producto": producto,
                        "producto_id": producto.pk,
                        # El color que pidió el BOM (``None`` sin color): la llave del consumo.
                        "variante_bom_id": variante.pk if variante is not None else None,
                        # La variante de la existencia descontada: la del movimiento.
                        "producto_variante_id": existencia.producto_variante_id,
                        "existencia_id": existencia.pk,
                        "almacen_id": existencia.almacen_id,
                        "ubicacion_id": existencia.ubicacion_id,
                        "cantidad_before": cantidad_actual,
                        "cantidad_after": cantidad_nueva,
                        "cantidad_consumida": cantidad_consumida,
                    }
                )
                restante -= cantidad_consumida

        return consumos

    @staticmethod
    def _registrar_consumo(op, consumos):
        # Un renglón por material: producto y el color que pidió el BOM.
        consumo = ConsumoProduccion.objects.create(op=op)
        resumen = {}

        for item in consumos:
            llave = (item["producto_id"], item.get("variante_bom_id"))
            if llave not in resumen:
                resumen[llave] = {
                    "producto": item["producto"],
                    "producto_variante_id": llave[1],
                    "cantidad": Decimal("0.0000"),
                }
            resumen[llave]["cantidad"] += item["cantidad_consumida"]

        ConsumoProduccionDetalle.objects.bulk_create(
            [
                ConsumoProduccionDetalle(
                    consumo_produccion=consumo,
                    producto=data["producto"],
                    producto_variante_id=data["producto_variante_id"],
                    cantidad=data["cantidad"].quantize(QTY_PRECISION, rounding=ROUND_HALF_UP),
                )
                for data in resumen.values()
            ]
        )
        return consumo

    @staticmethod
    def _registrar_movimiento_inventario(op, user, consumos):
        movimiento = MovimientoInventario.objects.create(
            empresa=op.empresa,
            sucursal=op.sucursal,
            pedido=op.pedido,
            entrega_id=None,
            devolucion_id=None,
            ajuste_inventario_id=None,
            tipo_movimiento=TipoMovimiento.SALIDA,
            usuario=user,
            observaciones=f"Consumo automático de insumos para OP {op.folio_op}",
            recepcion_id=None,
            transferencia_id=None,
            op=op,
        )

        detalles = MovimientoInventarioDetalle.objects.bulk_create(
            [
                MovimientoInventarioDetalle(
                    movimiento_inventario=movimiento,
                    producto_id=item["producto_id"],
                    # Un consumo = una existencia: su variante (o ninguna).
                    producto_variante_id=item["producto_variante_id"],
                    ubicacion_origen_id=item["ubicacion_id"],
                    ubicacion_destino_id=None,
                    # El almacén de la existencia consumida, como en ventas (EC-821).
                    almacen_id=item["almacen_id"],
                    lote_id=None,
                    serie_id=None,
                    cantidad=item["cantidad_consumida"],
                    costo_unitario=Decimal("0"),
                    cantidad_antes=item["cantidad_before"],
                    cantidad_despues=item["cantidad_after"],
                )
                for item in consumos
            ]
        )
        # Los insumos salen al costo promedio vigente (#809).
        costeo.costear(op.empresa_id, [(d, -d.cantidad, None) for d in detalles], costeo.Origen.CONSUMO_OP)
        return movimiento

    @staticmethod
    def _registrar_auditoria(op, user, consumos, request=None):
        if not op.empresa_id:
            return None

        items = [
            {
                "producto_id": item["producto_id"],
                "producto_variante_id": item["producto_variante_id"],
                "almacen_id": item["almacen_id"],
                "ubicacion_id": item["ubicacion_id"],
                "cantidad_before": str(item["cantidad_before"]),
                "cantidad_after": str(item["cantidad_after"]),
                "delta": str(-item["cantidad_consumida"]),
            }
            for item in consumos
        ]

        ip = None
        user_agent = None
        if request is not None:
            ip = ip_auditoria(request)
            user_agent = request.META.get("HTTP_USER_AGENT")

        return AuditoriaEvento.objects.create(
            empresa=op.empresa,
            usuario=user if getattr(user, "pk", None) else None,
            modulo="inventarios",
            accion="SALIDA",
            tabla="existencias",
            id_registro=str(op.op_id),
            antes_json={"items": items, "op_id": op.op_id, "folio_op": op.folio_op},
            despues_json={
                "empresa_id": op.empresa_id,
                "sucursal_id": op.sucursal_id,
                "op_id": op.op_id,
                "folio_op": op.folio_op,
                "items": items,
            },
            ip=ip,
            user_agent=user_agent,
        )

    @staticmethod
    @transaction.atomic
    def save_orden_produccion(validated_data, user, request=None):
        # La OP se crea solo si el BOM es consistente y existe inventario
        # suficiente para descontar automáticamente los insumos requeridos.
        op_rows = validated_data.pop("orden_produccion_detalle")
        pedidos = validated_data.pop("pedidos_ids", None)
        empresa = validated_data["empresa"]
        sucursal = validated_data["sucursal"]
        plan = OrdenProduccionService._build_consumption_plan(op_rows, empresa)

        # #1900: sin serie de OP activa en la sucursal, o con su rango agotado, el 400 de
        # Finanzas (EC-1115) en vez del 500. Sólo esta ``ValidationError`` de Django: la de
        # DRF revierte el alta completa, también el cambio de estatus de la pre-orden.
        try:
            folio_op = generate_op_folio(empresa, sucursal)
        except DjangoValidationError as exc:
            raise ValidationError({"serie_folio": exc.messages})
        op = OrdenProduccion.objects.create(
            folio_op=folio_op,
            usuario_asignado=user,
            **validated_data,
        )
        bulk_data = []
        for row in op_rows:
            bulk_data.append(OrdenProduccionDetalle(op=op, **row))
        OrdenProduccionDetalle.objects.bulk_create(bulk_data)
        from produccion.api.serializers import ligar_pedidos_op
        ligar_pedidos_op(op, pedidos)

        consumos = OrdenProduccionService._discount_existencias(plan, empresa, sucursal)
        consumo = OrdenProduccionService._registrar_consumo(op, consumos)
        movimiento = OrdenProduccionService._registrar_movimiento_inventario(op, user, consumos)
        auditoria = OrdenProduccionService._registrar_auditoria(op, user, consumos, request=request)

        # Sin apartado: lo que consumió esta OP puede dejar sin material a una
        # pre-orden "Lista para producir" de la misma sucursal.
        from produccion.services.pre_orden_service import recalcular_listas
        transaction.on_commit(lambda: recalcular_listas(empresa.pk, sucursal.pk, op))

        return {
            "op": op,
            "consumo_produccion": consumo,
            "movimiento_inventario": movimiento,
            "auditoria_evento": auditoria,
        }
    
    @staticmethod
    def get_formatted_op_detalle(op_id, request=None, base=None):
        # Consultas fijas, sin importar renglones, consumos ni pedidos (EC-880):
        # OP con sus FK de encabezado (las etiquetas y ``pedido_vinculado`` del
        # serializer) + renglones activos con sus FK + insumos del BOM +
        # consumos + sus renglones + pedidos ligados con su cliente.
        # ``base``: queryset ya acotado (alcance del usuario); ``None`` si la OP
        # no está en él, en la misma consulta que la lee.
        from produccion.api.serializers import anotar_pre_orden
        op = anotar_pre_orden((OrdenProduccion.objects if base is None else base).filter(pk=op_id)).select_related(
            'empresa', 'sucursal', 'pedido__cliente', 'usuario_asignado', 'cancelado_por',
        ).prefetch_related(
            # Sólo renglones activos (EC-880), como el listado y los KPIs. Por ``pk``:
            # productos y colores salen en el orden de captura (EC-1080).
            models.Prefetch(
                'orden_produccion_detalle',
                queryset=OrdenProduccionDetalle.objects.filter(activo=True).order_by('pk').select_related(
                    'producto_variante__producto',
                    'producto_variante__talla',
                    'producto_variante__color',
                    'variante_produccion__talla',
                    'variante_produccion__color',
                    'bom',
                ).prefetch_related(
                    models.Prefetch(
                        'bom__materia_prima_detalle',
                        # ``componente__unidad_medida``: una sola unidad por material (#1140).
                        # ``componente_variante__color``: el color de la materia prima.
                        queryset=BomDetalle.objects.select_related(
                            'componente__unidad_medida', 'unidad', 'componente_variante__color',
                        ),
                    ),
                ),
            ),
            # ``unidad_medida``: la ``unidad`` de ``consumos_resumen`` (EC-880);
            # ``producto_variante__color``: el color de la materia prima consumida.
            models.Prefetch(
                'consumoproduccion_set__detalles',
                queryset=ConsumoProduccionDetalle.objects.select_related(
                    'producto__unidad_medida', 'producto_variante__color',
                ),
            ),
            # ``pedidos[].cliente`` (EC-880): una consulta para todos los pedidos.
            models.Prefetch(
                'op_pedidos',
                queryset=OrdenProduccionPedido.objects.select_related('pedido__cliente'),
            ),
        ).first()

        if not op:
            return None

        products_data = {}
        # Unidad del BOM por material: respaldo de ``consumos_resumen`` cuando
        # el producto no tiene ``unidad_medida`` (#1140).
        unidad_bom = {}

        for detail in op.orden_produccion_detalle.all():
            variant = detail.producto_variante
            if variant is not None:
                product = variant.producto
                if not product:
                    continue
                product_id, product_nombre = product.id, product.nombre
                product_codigo, product_proscai = product.codigo, product.cod_proscai
            elif detail.variante_produccion is not None:
                # Muestra sin catálogo: se agrupa por la línea de muestra que la
                # originó (cada talla es una variante de producción distinta).
                variant = detail.variante_produccion
                product_id = f"mp-{variant.pedido_detalle_id or variant.pk}"
                product_nombre = variant.nombre or variant.sku
                product_codigo, product_proscai = None, None
            else:
                continue

            if product_id not in products_data:
                products_data[product_id] = {
                    "nombre": product_nombre,
                    "codigo": product_codigo,
                    "cod_proscai": product_proscai or None,
                    "skus": {},
                    "cantidades": {
                        "total": 0.0,
                        "tallas": {}
                    },
                    "habilitacion": {},
                    "habilitacion_con_desperdicio": {},
                }

            p_data = products_data[product_id]

            # 1. Cantidades
            qty = float(detail.cantidad)
            p_data["cantidades"]["total"] += qty
            talla_name = variant.talla.nombre if variant.talla else "N/A"
            color_name = variant.color.nombre if variant.color else "N/A"
            talla_color_key = (talla_name, color_name)
            p_data["cantidades"]["tallas"][talla_color_key] = p_data["cantidades"]["tallas"].get(talla_color_key, 0.0) + qty
            p_data["skus"].setdefault(talla_color_key, getattr(variant, "sku", None))

            # 2. Habilitacion (materia prima)
            if detail.bom:
                for bom_det in detail.bom.materia_prima_detalle.all():
                    if not bom_det.activo or not bom_det.componente:
                        continue

                    comp = bom_det.componente
                    color = bom_det.componente_variante
                    if color is None:
                        # ``cod_proscai`` y, sin él, ``codigo`` (``Producto.clave_material``, #1689).
                        code = comp.clave_material
                        name = comp.nombre
                    else:
                        # Con color: el código de artículo de la variante y "Material - Color".
                        code = ProductoVariante.clave_material_de(color.sku, color.cod_proscai)
                        name = ProductoVariante.nombre_material_de(comp.nombre, color.color.nombre)
                    # Una sola unidad por material en todo el detalle (#1140):
                    # la del producto y, si no tiene, la del renglón del BOM.
                    unidad = unidad_del_material(comp, bom_det.unidad)
                    unit = unidad.clave.upper() if unidad is not None and unidad.clave else ""
                    if bom_det.unidad is not None:
                        unidad_bom.setdefault(comp.pk, bom_det.unidad)

                    bom_qty = float(bom_det.cantidad)
                    needed = qty * bom_qty

                    key = (code, name, unit, bom_det.componente_variante_id)
                    p_data["habilitacion"][key] = p_data["habilitacion"].get(key, 0.0) + needed
                    con_desperdicio = p_data["habilitacion_con_desperdicio"]
                    con_desperdicio[key] = con_desperdicio.get(key, Decimal("0")) + (
                        OrdenProduccionService._cantidad_requerida(detail.cantidad, bom_det)
                    )

        productos_list = []
        for p_id, p_info in products_data.items():
            total_qty = p_info["cantidades"]["total"]
            total_qty_formatted = int(total_qty) if total_qty.is_integer() else round(total_qty, 2)

            tallas_list = []
            for (t_name, c_name), t_qty in p_info["cantidades"]["tallas"].items():
                t_qty_formatted = int(t_qty) if t_qty.is_integer() else round(t_qty, 2)
                tallas_list.append({
                    "talla": t_name,
                    "color": c_name,
                    "sku": p_info["skus"].get((t_name, c_name)),
                    "cantidad": t_qty_formatted
                })
            # Por color (en el orden en que aparece) y, dentro, tallas de chica a grande;
            # "N/A" (sin talla) al final (EC-1080).
            tallas_list = ordenar_tallas(
                tallas_list, talla=lambda t: None if t["talla"] == "N/A" else t["talla"], grupo=lambda t: t["color"],
            )

            habilitacion_list = []
            for (code, name, unit, variante_id), raw_qty in p_info["habilitacion"].items():
                raw_qty_formatted = int(raw_qty) if raw_qty.is_integer() else round(raw_qty, 4)

                habilitacion_list.append({
                    "codigo": code,
                    "descripcion": name,
                    "unidad": unit,
                    "total": raw_qty_formatted,
                    # Color de la materia prima (``componente_variante`` del BOM); ``None`` sin color.
                    "variante": variante_id,
                })

            productos_list.append({
                "nombre": p_info["nombre"],
                "codigo": p_info["codigo"],
                "cod_proscai": p_info["cod_proscai"],
                "cantidades": {
                    "total": total_qty_formatted,
                    "tallas": tallas_list
                },
                "habilitacion": habilitacion_list,
                # EC-880: misma forma que ``habilitacion`` pero con el desperdicio
                # del BOM y la fórmula del consumo real (``_cantidad_requerida``);
                # ``total`` como texto a 4 decimales, igual que ``consumos``.
                # ``habilitacion`` conserva su valor (sin desperdicio).
                "habilitacion_con_desperdicio": [
                    {"codigo": code, "descripcion": name, "unidad": unit, "total": str(total), "variante": variante_id}
                    for (code, name, unit, variante_id), total in p_info["habilitacion_con_desperdicio"].items()
                ],
            })

        from produccion.api.serializers import OrdenProduccionSerializer
        # ``request``: el costo de maquila solo viaja con permiso de costos (#1135).
        serializer = OrdenProduccionSerializer(op, context={"pedidos_con_cliente": True, "request": request})
        # El onboarding no publica ``orden_produccion_detalle`` (lo resumen
        # ``productos`` y ``consumos``): se quita antes de serializar, no
        # después, para no pagar sus variantes y BOM anidados (EC-1025).
        serializer.fields.pop("orden_produccion_detalle", None)
        res_data = serializer.data
        res_data["op_info"] = op.folio_op
        res_data["productos"] = productos_list
        from produccion.services.consumo_resumen import material_consumido
        res_data["consumos"] = [
            {
                "consumo_produccion_id": consumo.consumo_produccion_id,
                "detalles": [
                    {
                        "producto": detalle.producto_id,
                        # Con color: "Material - Color", su variante y su SKU.
                        **material_consumido(detalle),
                        "cantidad": str(detalle.cantidad),
                    }
                    for detalle in consumo.detalles.all()
                ],
            }
            for consumo in op.consumoproduccion_set.all()
        ]
        # EC-880: planeado/ajustes/actual por material, con la misma regla que
        # ``recalcular-consumos`` (``produccion.services.consumo_resumen``).
        from produccion.services.consumo_resumen import resumen_consumos_api
        res_data["consumos_resumen"] = resumen_consumos_api(
            (detalle for consumo in op.consumoproduccion_set.all() for detalle in consumo.detalles.all()),
            unidad_bom,
        )
        return res_data
