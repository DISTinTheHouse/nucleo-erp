"""Responsable de una factura de proveedor y de su CxP (EC-1014), y su filtro
``?responsable=`` (EC-1021).

La regla vive aquí dos veces, una junto a la otra: ``responsable_de_factura_proveedor``
para el campo serializado y ``filtrar_por_responsable`` para el listado. Si cambia una,
cambia la otra (``FiltroResponsableEC1021Tests`` compara ambas sobre los mismos datos).
"""

from django.db.models import F, Q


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


def filtrar_por_responsable(qs, usuario_id, prefijo=""):
    """Filas cuyo ``responsable`` serializado es ``usuario_id`` (EC-1021), en SQL.

    Los mismos pasos que ``responsable_de_factura_proveedor``: sin SM (una factura de
    maquila nunca tiene responsable, aunque tenga OC), con OC de la empresa de la
    factura y cuyo ``usuario`` es ``usuario_id``. Una OC sin usuario o sin empresa no
    coincide con ningún id, igual que en Python. ``prefijo`` es la ruta hasta la
    factura (``""`` sobre ``FacturaProveedor``, ``"factura_proveedor__"`` sobre
    ``CuentaPorPagar``). Solo une la OC (FK), así que no duplica filas. No decide si
    quien consulta puede ver al usuario: eso es de la vista.
    """
    return qs.filter(
        Q(**{
            f"{prefijo}salida_maquila__isnull": True,
            f"{prefijo}oc__usuario_id": usuario_id,
            f"{prefijo}oc__empresa_id": F(f"{prefijo}empresa_id"),
        })
    )
