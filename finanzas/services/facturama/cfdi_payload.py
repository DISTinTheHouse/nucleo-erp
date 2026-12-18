"""Payload de ``POST /3/cfdis`` (CFDI 4.0 de ingreso, API Web) a partir de una ``Factura``.

El emisor no viaja en el payload: es el perfil fiscal de la cuenta única de
Facturama. Doc: https://facturama.mx/docs/api-reference/endpoint/factura-cfdi/crea-un-cfdi-de-emision

Fuentes, en orden de preferencia:
- Receptor: los datos fiscales que el pedido congeló al capturarse
  (``cliente_rfc``, ``cliente_razon_social``...) y, si vienen vacíos, el ``Cliente``.
- Forma/método de pago y uso de CFDI: el pedido (el uso cae al del cliente).
- Conceptos: los renglones de la factura con las claves SAT del producto.

Antes de llamar a Facturama se junta TODO lo que falta y se regresa en un solo
``ErrorDeNegocio``: corregir un dato y volver a intentar no debe descubrir el
siguiente faltante de uno en uno.
"""

import re
from decimal import Decimal
from typing import NamedTuple

from django.db.models import Case, CharField, F, Func, Q, Sum, Value, When
from django.db.models.functions import Coalesce, NullIf, Upper
from django.db.models.lookups import Exact
from django.utils import timezone

from finanzas.exceptions import ErrorDeNegocio

RFC_RE = re.compile(r"^[A-Z&Ñ]{3,4}[0-9]{2}(0[1-9]|1[012])(0[1-9]|[12][0-9]|3[01])[A-Z0-9]{2}[0-9A]$")
CP_RE = re.compile(r"^[0-9]{5}$")

METODOS_PAGO = ("PUE", "PPD")
# Regla del SAT: un CFDI PPD lleva FormaPago 99 (por definir); la forma real va en el REP.
FORMA_PAGO_POR_DEFINIR = "99"


def _texto(valor):
    return (valor or "").strip()


def _numero(valor):
    # ``requests`` serializa con ``json.dumps``, que no acepta ``Decimal``.
    return float(valor or Decimal("0"))


def _no_se_puede_timbrar(titulo, errores):
    # Un solo mensaje en ``cfdi`` (el frontend muestra el primero de la primera clave);
    # el tipo de cambio va además en su campo, como en ``emitir/`` (#669).
    detalle = {"cfdi": f"{titulo} " + " ".join(errores.values())}
    if "tipo_cambio" in errores:
        detalle["tipo_cambio"] = errores["tipo_cambio"]
    return ErrorDeNegocio(detalle)


class ReceptorFiscal(NamedTuple):
    rfc: str | None
    razon_social: str | None
    regimen: object  # ``SatRegimenFiscal`` o ``None``
    codigo_postal: str | None
    uso_cfdi: str
    uso_cfdi_del_cliente: bool


def _primer_texto(*valores):
    """El primer valor no vacío sin espacios a los lados. Si todos vienen vacíos, ``""``
    o ``None`` según el último (el del cliente): así quien lo muestra conserva el
    vacío de siempre y ``_texto`` lo vuelve ``""`` para el timbrado."""
    for valor in valores:
        texto = _texto(valor)
        if texto:
            return texto
    return None if valores[-1] is None else ""


def pedido_de_la_factura(factura):
    """El pedido de la factura, o ``None`` si no tiene o es de otra empresa
    (datos previos al candado de escritura): ese no se lee. Lo usan el timbrado
    (#1203), ``desglose/`` y el detalle, para que el CFDI y la pantalla coincidan."""
    pedido = factura.pedido
    if pedido is not None and pedido.empresa_id != factura.empresa_id:
        return None
    return pedido


def q_factura_del_pedido(prefijo="", *, empresa_id=None):
    """``Q`` de la regla de ``pedido_de_la_factura`` para filtrar querysets: la
    factura es de su pedido solo si comparten empresa (#1203). ``prefijo`` es la
    ruta hasta la factura (``""`` sobre ``Factura``, ``"factura__"`` sobre
    ``FacturaDetalle``/``CuentaPorCobrar``). Única definición de la regla en
    consultas (EC-916): ``facturas_del_pedido`` y la trazabilidad la usan.

    ``empresa_id`` (#1258): la del pedido, cuando quien llama ya filtra por ese
    pedido y la conoce. Se compara con el valor en lugar de un JOIN a ``pedidos``:
    mismo resultado y menos tiempo de planificación."""
    empresa = F(f"{prefijo}pedido__empresa_id") if empresa_id is None else empresa_id
    return Q(**{f"{prefijo}empresa_id": empresa})


def metodo_pago_de_la_factura(factura):
    """PUE/PPD/NA del pedido de ``factura`` con la regla de ``pedido_de_la_factura``,
    normalizado como lo compara el REP (``_texto(...).upper()``): ``None`` sin pedido, si
    es de otra empresa o si queda vacío (EC-1107). De aquí deciden la validación del REP y
    ``factura_metodo_pago``/``facturas_ppd`` de la API, para que la pantalla y el timbrado
    nunca digan cosas distintas (un ``" ppd"`` guardado cuenta como PPD en los dos)."""
    return _texto(getattr(pedido_de_la_factura(factura), "metodo_pago", None)).upper() or None


#: Lo que ``str.strip()`` (``_texto``) quita: todo espacio en blanco Unicode. El ``TRIM``
#: de Postgres solo quita espacios, así que ``BTRIM`` recibe el mismo conjunto.
_ESPACIOS = "".join(chr(i) for i in range(0x3001) if chr(i).isspace())


def metodo_pago_de_la_factura_en_consulta(prefijo=""):
    """``metodo_pago_de_la_factura`` como expresión de consulta (EC-1107): la columna del
    pedido por JOIN, sin traer la fila del pedido, recortada y en mayúsculas como
    ``_texto(...).upper()``. ``prefijo`` como en ``q_factura_del_pedido``. Sin pedido, de
    otra empresa o vacío: ``NULL``."""
    metodo = Case(
        When(q_factura_del_pedido(prefijo), then=F(f"{prefijo}pedido__metodo_pago")),
        default=Value(None),
        output_field=CharField(),
    )
    recortado = Func(metodo, Value(_ESPACIOS), function="BTRIM", output_field=CharField())
    return NullIf(Upper(recortado), Value(""))


def q_factura_ppd(prefijo=""):
    """``Q`` de las facturas cuyo ``metodo_pago_de_la_factura`` es PPD (EC-1107). Sobre la
    expresión normalizada, nunca ``NULL`` (``Coalesce``): negado en un ``exclude`` una
    factura sin pedido cuenta como no PPD."""
    return Q(Exact(Coalesce(metodo_pago_de_la_factura_en_consulta(prefijo), Value("")), "PPD"))


def facturas_del_pedido(pedido):
    """Queryset de las facturas de ``pedido``: la misma regla de
    ``pedido_de_la_factura`` vista desde el pedido. Una factura de otra empresa
    que apunta a este pedido (datos previos al candado de escritura, #1203) no es
    suya. Sin filtros de ``activo`` ni de estatus: eso lo decide quien llama."""
    from finanzas.models import Factura

    return Factura.objects.filter(q_factura_del_pedido(empresa_id=pedido.empresa_id), pedido_id=pedido.pk)


#: Campos del pedido que el CFDI de ingreso copia al timbrar (``PaymentMethod`` y
#: ``PaymentForm`` en ``construir_payload_cfdi``) y que el REP y ``factura_metodo_pago``/
#: ``facturas_ppd`` siguen leyendo del pedido (EC-1107). Con un CFDI vigente no cambian
#: (#1886): el SAT no deja corregir un CFDI timbrado, se cancela y se vuelve a timbrar.
CAMPOS_DEL_PEDIDO_EN_EL_CFDI = {
    "metodo_pago": "El método de pago ya va en el CFDI de la factura {factura} de este pedido: "
                   "para cambiarlo, cancela antes ese CFDI.",
    "forma_pago": "La forma de pago ya va en el CFDI de la factura {factura} de este pedido: "
                  "para cambiarla, cancela antes ese CFDI.",
}


def factura_con_cfdi_vigente(pedido):
    """``(id, folio)`` de la primera factura de ``pedido`` (regla de ``facturas_del_pedido``)
    con un CFDI vigente (``Factura.Q_CFDI_VIGENTE``), o ``None``. Una consulta (#1886)."""
    from finanzas.models import Factura

    return (
        facturas_del_pedido(pedido).filter(Factura.Q_CFDI_VIGENTE)
        .order_by("id").values_list("id", "folio").first()
    )


def errores_pago_con_cfdi_vigente(pedido, datos):
    """#1886: ``{campo: mensaje}`` si ``datos`` cambia el método o la forma de pago de
    ``pedido`` y éste tiene una factura con CFDI vigente; ``{}`` si no. Solo cuenta un cambio
    real, comparado como lo lee el timbrado (``_texto(...).upper()``): reenviar lo guardado
    (un formulario completo) pasa, y sin cambio no se consulta. Única definición de la regla:
    la usan el PATCH/PUT del pedido, ``editar-mesa-control/`` y el admin."""
    cambiados = [
        campo for campo in CAMPOS_DEL_PEDIDO_EN_EL_CFDI
        if campo in datos and _texto(datos[campo]).upper() != _texto(getattr(pedido, campo)).upper()
    ]
    if not cambiados:
        return {}
    factura = factura_con_cfdi_vigente(pedido)
    if factura is None:
        return {}
    nombre = _texto(factura[1]) or f"#{factura[0]}"
    return {campo: CAMPOS_DEL_PEDIDO_EN_EL_CFDI[campo].format(factura=nombre) for campo in cambiados}


def receptor_fiscal(pedido, cliente):
    """Datos fiscales del receptor de una factura (EC-904): los que el pedido congeló
    al capturarse y, si vienen vacíos, los del ``Cliente``. El uso de CFDI es el del
    pedido o, si no trae, el del cliente.

    Es la regla del timbrado (``_receptor``) y la misma que muestran ``desglose/`` y el
    detalle de la factura, para que el PDF no se separe de lo timbrado. ``pedido``
    lo elige quien llama con ``pedido_de_la_factura`` (timbrado, ``desglose/`` y el
    detalle), que ignora uno de otra empresa.
    """
    uso_pedido = _texto(getattr(pedido, "uso_cfdi", None))
    return ReceptorFiscal(
        rfc=_primer_texto(getattr(pedido, "cliente_rfc", None), cliente.rfc),
        razon_social=_primer_texto(getattr(pedido, "cliente_razon_social", None), cliente.razon_social),
        regimen=getattr(pedido, "cliente_regimen_fiscal", None) or cliente.sat_regimen_fiscal,
        codigo_postal=_primer_texto(getattr(pedido, "cliente_codigo_postal", None), cliente.codigo_postal),
        uso_cfdi=uso_pedido or _texto(getattr(cliente.sat_uso_cfdi, "codigo", None)),
        uso_cfdi_del_cliente=not uso_pedido,
    )


def _receptor(factura, errores):
    datos = receptor_fiscal(pedido_de_la_factura(factura), factura.cliente)
    rfc, nombre, regimen = _texto(datos.rfc), _texto(datos.razon_social), datos.regimen
    cp, uso = _texto(datos.codigo_postal), datos.uso_cfdi

    rfc = rfc.upper()
    if not RFC_RE.match(rfc):
        errores["rfc"] = f"El RFC del cliente ({rfc or 'vacío'}) no es válido."
    if not nombre:
        errores["razon_social"] = "El cliente no tiene razón social (debe ser igual a su constancia fiscal)."
    if regimen is None:
        errores["regimen_fiscal"] = "El cliente no tiene régimen fiscal."
    if not CP_RE.match(cp):
        errores["codigo_postal"] = "El cliente no tiene código postal fiscal válido (5 dígitos)."
    if not uso:
        errores["uso_cfdi"] = "Ni el pedido ni el cliente tienen uso de CFDI."

    return {
        "Rfc": rfc,
        "Name": nombre,
        "CfdiUse": uso,
        "FiscalRegime": getattr(regimen, "codigo", ""),
        "TaxZipCode": cp,
    }


def _claves_servicio_defecto(renglones, errores):
    """Claves SAT por defecto de los servicios extras sin las suyas (#744).
    ``(None, None)`` si no hacen falta; ``None`` (con error) si faltan en el catálogo."""
    if not any(r.pedido_servicio_extra_id and not (
        r.pedido_servicio_extra.sat_prodserv_id and r.pedido_servicio_extra.sat_unidad_id
    ) for r in renglones):
        return (None, None)
    from finanzas.services.factura_service import SAT_SERVICIO_DEFECTO
    from nucleo.models import SatClaveProdServ, SatClaveUnidad

    prodserv = SatClaveProdServ.objects.filter(codigo=SAT_SERVICIO_DEFECTO[0]).first()
    unidad = SatClaveUnidad.objects.filter(codigo=SAT_SERVICIO_DEFECTO[1]).first()
    if prodserv is None or unidad is None:
        errores["servicios_extras"] = (
            f"Falta en el catálogo SAT la clave de servicio por defecto {SAT_SERVICIO_DEFECTO[0]}/"
            f"{SAT_SERVICIO_DEFECTO[1]}; asígnale claves al servicio."
        )
        return None
    return (prodserv, unidad)


def _conceptos(factura, errores):
    renglones = list(
        factura.factura_detalles.select_related(
            "producto__sat_prodserv", "producto__sat_unidad", "pedido_detalle_talla__talla",
            "pedido_servicio_extra__sat_prodserv", "pedido_servicio_extra__sat_unidad",
        ).order_by("id")
    )
    if not renglones:
        errores["factura_detalles"] = "La factura no tiene conceptos."
        return []

    sin_claves = sorted({
        r.producto.nombre for r in renglones
        if r.producto is not None and (r.producto.sat_prodserv is None or r.producto.sat_unidad is None)
    })
    if sin_claves:
        errores["productos"] = (
            "Productos sin clave SAT de producto/servicio o de unidad: " + ", ".join(sin_claves) + "."
        )
        return []

    servicio_defecto = _claves_servicio_defecto(renglones, errores)
    if servicio_defecto is None:
        return []

    conceptos = []
    for r in renglones:
        producto = r.producto
        servicio = r.pedido_servicio_extra
        if servicio is not None:  # #744
            prodserv = servicio.sat_prodserv or servicio_defecto[0]
            unidad = servicio.sat_unidad or servicio_defecto[1]
            descripcion = servicio.nombre
        else:
            talla = getattr(getattr(r.pedido_detalle_talla, "talla", None), "nombre", None)
            prodserv, unidad = producto.sat_prodserv, producto.sat_unidad
            descripcion = f"{producto.nombre} - Talla {talla}" if talla else producto.nombre
        base = r.subtotal - r.descuento
        concepto = {
            "ProductCode": prodserv.codigo,
            "Description": descripcion,
            "Unit": unidad.descripcion[:20],
            "UnitCode": unidad.codigo,
            "UnitPrice": _numero(r.precio_unitario),
            "Quantity": _numero(r.cantidad),
            "Subtotal": _numero(r.subtotal),
            "Discount": _numero(r.descuento),
            "TaxObject": "02",
            "Taxes": [{
                "Name": "IVA",
                "Rate": _numero(r.porcentaje_impuesto / Decimal("100")),
                "Base": _numero(base),
                "Total": _numero(r.impuesto),
                "IsRetention": False,
            }],
            "Total": _numero(r.total),
        }
        # ``codigo`` y, sin él, ``cod_proscai`` (``Producto.identificador``, #1689).
        identificador = producto and producto.identificador
        if identificador:
            concepto["IdentificationNumber"] = identificador
        conceptos.append(concepto)
    return conceptos


def construir_payload_cfdi(factura):
    """Payload de Facturama; levanta ``ErrorDeNegocio`` con todos los faltantes juntos."""
    errores = {}
    pedido = pedido_de_la_factura(factura)

    lugar = _texto(factura.sucursal.cp)
    if not CP_RE.match(lugar):
        errores["sucursal"] = (
            f"La sucursal {factura.sucursal.nombre} no tiene código postal válido "
            "(5 dígitos) para el lugar de expedición."
        )
    moneda, tipo_cambio = _texto(factura.moneda.codigo_iso).upper(), factura.tipo_cambio_mxn()
    if tipo_cambio is None:
        errores["tipo_cambio"] = f"La factura está en {moneda} y no tiene tipo de cambio."
    if not _texto(factura.folio):
        errores["folio"] = "La factura no tiene folio."

    metodo = forma = ""
    if pedido is None:
        errores["pedido"] = "La factura no tiene pedido: de ahí salen la forma y el método de pago."
    else:
        metodo = _texto(pedido.metodo_pago).upper()
        forma = _texto(pedido.forma_pago)
        if metodo not in METODOS_PAGO:
            errores["metodo_pago"] = f"El pedido no tiene método de pago PUE o PPD ({metodo or 'vacío'})."
        elif metodo == "PPD":
            forma = FORMA_PAGO_POR_DEFINIR
        elif not forma:
            errores["forma_pago"] = "El pedido no tiene forma de pago."

    receptor = _receptor(factura, errores)
    conceptos = _conceptos(factura, errores)
    if errores:
        raise _no_se_puede_timbrar("No se puede timbrar.", errores)

    payload = {
        "NameId": "1",
        "CfdiType": "I",
        "ExpeditionPlace": lugar,
        "Currency": moneda,
        "Exportation": "01",
        "PaymentForm": forma,
        "PaymentMethod": metodo,
        "Folio": factura.folio,
        "Receiver": receptor,
        "Items": conceptos,
    }
    if moneda != "MXN":  # EC-581: Facturama lo llama ``CurrencyExchangeRate`` (no ``ExchangeRate``)
        payload["CurrencyExchangeRate"] = _numero(tipo_cambio)
    serie = _texto(getattr(factura.serie_folio, "serie", None))
    if serie:
        payload["Serie"] = serie
    if pedido is not None and _texto(pedido.folio):
        payload["OrderNumber"] = _texto(pedido.folio)[:100]
    return payload


# --- REP: complemento de pago (CFDI tipo P) de un cobro ---------------------

FORMA_PAGO_COBRO = {"Efectivo": "01", "Cheque": "02", "Transferencia": "03", "Tarjeta": "04"}
CENTAVO = Decimal("0.01")


def construir_payload_rep(cobro):
    """Payload del REP de un cobro aplicado a facturas PPD timbradas.

    Por factura: parcialidad = cobros previos + 1 y saldo anterior = total menos
    lo cobrado antes (por ``fecha_cobro``, ``id``). El IVA se desglosa con la tasa
    de los renglones de la factura.
    """
    from finanzas.models import CobroDetalle, CuentaPorCobrar

    detalles = list(cobro.cobro_detalles.select_related(
        "cxc__factura__pedido__cliente_regimen_fiscal", "cxc__factura__cliente__sat_regimen_fiscal",
        "cxc__factura__sucursal", "cxc__factura__serie_folio",
    ))
    errores = {}
    if not detalles:
        errores["detalles"] = "El cobro no tiene facturas aplicadas."
    forma = FORMA_PAGO_COBRO.get(cobro.metodo_pago)
    if not forma:
        errores["forma_pago"] = f"Método de cobro sin forma de pago SAT ({cobro.metodo_pago})."
    moneda = (cobro.moneda or cobro.cuenta_bancaria.moneda).codigo_iso.upper()
    if moneda != "MXN" and cobro.tipo_cambio <= 0:
        errores["tipo_cambio"] = "El cobro no tiene tipo de cambio."

    documentos = []
    for d in detalles:
        f = d.cxc.factura
        # EC-1111: la regla de las líneas del cobro (la CxC efectiva y su factura, de la
        # empresa del cobro), sin consultas: la factura viene en ``select_related``. Se
        # nombra la línea por su CxC: ni el folio ni otro dato de la otra empresa.
        if not d.cxc.admite_cobro_de_la_empresa(cobro.empresa_id):
            errores[f"cxc{d.cxc_id}"] = CuentaPorCobrar.mensaje_otra_empresa(d.cxc_id)
            continue
        if not f.cfdi_uuid:
            errores[f"f{f.pk}"] = f"La factura {f.folio} no está timbrada."
            continue
        if f.cancelada_o_en_cancelacion:  # #596, #733
            errores[f"f{f.pk}"] = f"La factura {f.folio} está cancelada o su cancelación está en proceso."
            continue
        # EC-1107: el pedido de ``pedido_de_la_factura`` (no el de otra empresa), la misma
        # regla que ``factura_metodo_pago``/``facturas_ppd`` de la API.
        if _texto(metodo_pago_de_la_factura(f)).upper() != "PPD":
            errores[f"f{f.pk}"] = f"La factura {f.folio} no es PPD: no lleva complemento de pago."
            continue
        if f.moneda.codigo_iso.upper() != moneda:
            errores[f"f{f.pk}"] = f"La factura {f.folio} está en {f.moneda.codigo_iso} y el cobro en {moneda}."
            continue
        # EC-1111: sólo cobros de la empresa de éste; uno de otra empresa sobre la misma CxC
        # (dato viejo) no es una parcialidad de este emisor ni baja su saldo.
        previos = CobroDetalle.objects.filter(
            cxc=d.cxc, cobro__activo=True, cobro__estatus="Aplicado", cobro__empresa_id=cobro.empresa_id,
        ).exclude(cobro=cobro).filter(_cobros_previos(cobro))
        pagado_antes = sum((p.importe_aplicado for p in previos), Decimal("0"))
        # #579: las notas de crédito emitidas también bajan el saldo.
        pagado_antes += f.nota_creditos.filter(estatus="Emitida", fecha_emision__lte=cobro.fecha_cobro).aggregate(t=Sum("total"))["t"] or Decimal("0")
        documentos.append({
            "Uuid": f.cfdi_uuid,
            "Serie": _texto(getattr(f.serie_folio, "serie", None)) or None,
            "Folio": f.folio,
            "Currency": moneda,
            "EquivalenceDocRel": 1,
            "PartialityNumber": len(previos) + 1,
            "PreviousBalanceAmount": _numero(f.total - pagado_antes),
            "AmountPaid": _numero(d.importe_aplicado),
            "TaxObject": "02",
            "Taxes": _iva_proporcional(f, d.importe_aplicado),
        })

    # EC-1111: receptor y lugar de expedición sólo con las facturas de la empresa del
    # cobro; una ajena ya rechazó el REP arriba y sus datos no deben llegar al mensaje.
    propios = [d for d in detalles if d.cxc.admite_cobro_de_la_empresa(cobro.empresa_id)]
    factura = propios[0].cxc.factura if propios else None
    rfcs = {_texto(receptor_fiscal(pedido_de_la_factura(d.cxc.factura), d.cxc.factura.cliente).rfc).upper() for d in propios}
    if len(rfcs) > 1:  # #582: un REP tiene un solo receptor
        errores["receptor"] = "Las facturas del cobro tienen distinto RFC receptor: haz un cobro por receptor."
    receptor = _receptor(factura, errores) if factura else {}
    lugar = _texto(factura.sucursal.cp) if factura else ""
    if factura and not CP_RE.match(lugar):
        errores["sucursal"] = "La sucursal de la factura no tiene código postal válido."
    if errores:
        raise ErrorDeNegocio({"rep": "No se puede timbrar el REP. " + " ".join(errores.values())})

    receptor["CfdiUse"] = "CP01"
    pago = {
        "Date": fecha_pago(cobro.fecha_cobro),
        "PaymentForm": forma,
        "Currency": moneda,
        "Amount": _numero(sum((d.importe_aplicado for d in detalles), Decimal("0"))),
        "RelatedDocuments": documentos,
    }
    if moneda != "MXN":
        pago["ExchangeRate"] = _numero(cobro.tipo_cambio)
    if _texto(cobro.referencia_operacion):
        pago["OperationNumber"] = _texto(cobro.referencia_operacion)[:100]
    return {
        "NameId": "14",
        "CfdiType": "P",
        "ExpeditionPlace": lugar,
        "Receiver": receptor,
        "Complemento": {"Payments": [pago]},
    }


def _iva_proporcional(factura, importe):
    """IVA del pago por tasa (#580): cada tasa de la factura en proporción al pago."""
    factor = importe / factura.total if factura.total else Decimal("0")
    grupos = {}
    for r in factura.factura_detalles.all():
        base, iva = grupos.get(r.porcentaje_impuesto, (Decimal("0"), Decimal("0")))
        grupos[r.porcentaje_impuesto] = (base + r.subtotal - r.descuento, iva + r.impuesto)
    return [
        {"Name": "IVA", "Rate": _numero(tasa / Decimal("100")), "Base": _numero((base * factor).quantize(CENTAVO)),
         "Total": _numero((iva * factor).quantize(CENTAVO)), "IsRetention": False}
        for tasa, (base, iva) in grupos.items()
    ]


def fecha_pago(fecha):
    """Fecha del pago para el REP. El SAT rechaza fechas futuras: un cobro de hoy
    lleva la hora actual (las 12:00 aún no llegan en la mañana); uno anterior, 12:00."""
    ahora = timezone.localtime()
    hora = ahora.strftime("%H:%M:%S") if fecha >= ahora.date() else "12:00:00"
    return f"{fecha.isoformat()}T{hora}"


def _cobros_previos(cobro):
    """Cobros anteriores a éste: antes por fecha, o mismo día con id menor."""
    from django.db.models import Q

    return Q(cobro__fecha_cobro__lt=cobro.fecha_cobro) | Q(
        cobro__fecha_cobro=cobro.fecha_cobro, cobro_id__lt=cobro.pk
    )


# --- Nota de crédito: CFDI de egreso relacionado a la factura ---------------

def construir_payload_nota_credito(nota):
    """CFDI tipo E (uso G02, PUE) relacionado (01) al UUID de su factura.

    Un solo concepto (bonificación/descuento, clave 84111506 "servicios de
    facturación", unidad ACT) por el subtotal de la nota, con el IVA a la tasa de
    los renglones de la factura.
    """
    factura = nota.factura
    errores = {}
    if not factura.cfdi_uuid:
        errores["factura"] = f"La factura {factura.folio} no está timbrada."
    if (nota.total or 0) <= 0:
        errores["total"] = "La nota debe tener un total mayor a 0."
    forma = _texto(getattr(pedido_de_la_factura(factura), "forma_pago", None))
    if not forma:
        errores["forma_pago"] = "El pedido de la factura no tiene forma de pago."
    lugar = _texto(factura.sucursal.cp)
    if not CP_RE.match(lugar):
        errores["sucursal"] = "La sucursal de la factura no tiene código postal válido."
    # La nota va en la moneda y con el tipo de cambio de su factura (EC-581).
    moneda, tipo_cambio = _texto(factura.moneda.codigo_iso).upper(), factura.tipo_cambio_mxn()
    if tipo_cambio is None:
        errores["tipo_cambio"] = f"La factura está en {moneda} y no tiene tipo de cambio."
    receptor = _receptor(factura, errores)
    if errores:
        raise _no_se_puede_timbrar("No se puede timbrar la nota.", errores)

    tasa = (factura.factura_detalles.values_list("porcentaje_impuesto", flat=True).first() or Decimal("0")) / Decimal("100")
    receptor["CfdiUse"] = "G02"
    payload = {
        "NameId": "2",
        "CfdiType": "E",
        "ExpeditionPlace": lugar,
        "Currency": moneda,
        "Exportation": "01",
        "PaymentForm": forma,
        "PaymentMethod": "PUE",
        "Receiver": receptor,
        "Relations": {"Type": "01", "Cfdis": [{"Uuid": factura.cfdi_uuid}]},
        "Items": [{
            "ProductCode": "84111506",
            "Description": f"Nota de crédito {nota.folio or nota.pk}" + (f": {nota.motivo}" if nota.motivo else ""),
            "Unit": "Actividad",
            "UnitCode": "ACT",
            "UnitPrice": _numero(nota.subtotal),
            "Quantity": 1.0,
            "Subtotal": _numero(nota.subtotal),
            "TaxObject": "02",
            "Taxes": [{"Name": "IVA", "Rate": _numero(tasa), "Base": _numero(nota.subtotal),
                       "Total": _numero(nota.impuestos), "IsRetention": False}],
            "Total": _numero(nota.total),
        }],
    }
    if _texto(nota.folio):
        payload["Folio"] = _texto(nota.folio)[:40]
    if moneda != "MXN":
        payload["CurrencyExchangeRate"] = _numero(tipo_cambio)
    return payload

