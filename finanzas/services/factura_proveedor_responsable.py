"""Responsable de una factura de proveedor y de su CxP (EC-1014)."""


def responsable_de_factura_proveedor(factura):
    """El ``usuario`` de la OC de la factura, o ``None``.

    La SM manda sobre la OC: una factura de maquila no tiene responsable aunque alguien
    le haya puesto una OC. La OC debe ser de la empresa de la factura. No se compara
    ``Usuario.empresa``: es la empresa activa y cambia con el tiempo.

    Para no consultar por fila, ``oc__usuario`` debe venir en ``select_related``.
    """
    if factura is None or factura.salida_maquila_id or not factura.oc_id:
        return None
    oc = factura.oc
    return oc.usuario if oc.empresa_id == factura.empresa_id else None
