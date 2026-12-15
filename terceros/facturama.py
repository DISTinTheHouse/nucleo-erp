"""Clientes del ERP en el catálogo de clientes de Facturama (EC-510/511/512).

Solo para la empresa dueña de la cuenta. Si Facturama no guarda el cambio se
levanta ``ValidationError`` y quien llama (dentro de un ``atomic``) no lo guarda
en el ERP tampoco.
"""

from rest_framework.exceptions import ValidationError

from finanzas.services.factura_timbrado_service import _mensaje
from finanzas.services.facturama.acceso import empresa_usa_facturama
from finanzas.services.facturama.exceptions import FacturamaAPIException
from finanzas.services.facturama.service import FacturamaService


def _payload(cliente):
    datos = {
        "Email": (cliente.correo or "").strip(),
        "Rfc": (cliente.rfc or "").strip().upper(),
        "Name": (cliente.razon_social or "").strip(),
        "FiscalRegime": getattr(cliente.sat_regimen_fiscal, "codigo", ""),
        "CfdiUse": getattr(cliente.sat_uso_cfdi, "codigo", ""),
        "TaxZipCode": (cliente.codigo_postal or "").strip(),
    }
    municipio = (cliente.delegacion or "").strip()
    ciudad = (cliente.ciudad or "").strip()
    domicilio = {
        "Street": (cliente.direccion_fiscal or "").strip(),
        "ExteriorNumber": (cliente.numero_exterior or "").strip(),  # #1899
        "InteriorNumber": (cliente.numero_interior or "").strip(),  # #1899
        "Neighborhood": (cliente.colonia or "").strip(),
        "ZipCode": (cliente.codigo_postal or "").strip(),
        # La localidad es ``ciudad`` (de la CSF) solo si el municipio va aparte en
        # ``delegacion`` y es otro: sin delegación, ``ciudad`` ya es el municipio (#1899).
        "Locality": ciudad if municipio and ciudad.upper() != municipio.upper() else "",
        # El municipio vive en ``delegacion``; los clientes ya sincronizados lo tienen vacío y
        # siguen mandando ``ciudad`` como antes (EC-1114).
        "Municipality": municipio or ciudad,
        "State": (cliente.estado or "").strip(),
        "Country": "MEXICO",
    }
    datos["Address"] = {k: v for k, v in domicilio.items() if v}
    return {k: v for k, v in datos.items() if v}


def _llamar(metodo, ruta, **kwargs):
    try:
        return getattr(FacturamaService().client, metodo)(ruta, **kwargs)
    except FacturamaAPIException as exc:
        raise ValidationError({"facturama": f"Facturama no guardó el cambio: {_mensaje(exc)}"})


def faltantes(cliente):
    """Campos del ERP que Facturama exige para el cliente y aún están vacíos (#659).
    Sin faltantes el cliente está completo y se puede sincronizar ("verificado").
    La razón social no se completa con ``nombre``: el CFDI la exige tal cual (#672)."""
    valores = {
        "correo": cliente.correo,
        "rfc": cliente.rfc,
        "razon_social": cliente.razon_social,
        "sat_regimen_fiscal": cliente.sat_regimen_fiscal_id,
        "sat_uso_cfdi": cliente.sat_uso_cfdi_id,
        "codigo_postal": cliente.codigo_postal,
    }
    return [campo for campo, valor in valores.items() if not str(valor or "").strip()]


def sincronizar(cliente):
    """Alta (guarda el Id) o actualización en Facturama. ``False`` si la empresa no usa
    Facturama o si al cliente le falta algo que Facturama exige: se guarda en el ERP sin
    verificar y se sube al completarlo (#659)."""
    if not empresa_usa_facturama(cliente.empresa) or faltantes(cliente):
        return False
    datos = _payload(cliente)
    if cliente.facturama_id:
        _llamar("put", f"/Client/{cliente.facturama_id}", json={**datos, "Id": cliente.facturama_id})
    else:
        respuesta = _llamar("post", "/Client", json=datos)
        facturama_id = respuesta.get("Id") if isinstance(respuesta, dict) else None
        if not facturama_id:
            # Sin Id cada guardado volvería a crearlo en Facturama (#675): no se guarda nada.
            raise ValidationError({"facturama": "Facturama no regresó el Id del cliente; intenta de nuevo."})
        cliente.facturama_id = facturama_id
        cliente.save(update_fields=["facturama_id"])
    return True


def eliminar(cliente):
    if cliente.facturama_id and empresa_usa_facturama(cliente.empresa):
        _llamar("delete", f"/Client/{cliente.facturama_id}")


def consultar(cliente):
    if not cliente.facturama_id:
        raise ValidationError({"facturama": "El cliente no está en Facturama."})
    return _llamar("get", f"/Client/{cliente.facturama_id}")
