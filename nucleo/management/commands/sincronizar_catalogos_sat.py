"""Agrega a los catálogos SAT las claves que Facturama tiene y la BD no.

    python manage.py sincronizar_catalogos_sat            # simulación: solo reporta
    python manage.py sincronizar_catalogos_sat --aplicar  # guarda las claves nuevas

Regímenes, usos de CFDI, formas y métodos de pago, y unidades. Productos y servicios no:
Facturama solo deja buscarlos, no listarlos (``import_sat_prodserv`` los carga del Excel).

Solo agrega: no modifica, desactiva, reactiva ni borra una clave existente; las que difieren
se reportan. Primero descarga y valida los cinco catálogos y luego guarda todo en una
transacción: si uno falla, no cambia nada.
"""

from dataclasses import dataclass

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, models, transaction

from finanzas.services.facturama.client import FacturamaClient
from finanzas.services.facturama.exceptions import FacturamaAPIException
from nucleo.models import SatClaveUnidad, SatFormaPago, SatMetodoPago, SatRegimenFiscal, SatUsoCfdi


@dataclass(frozen=True)
class Catalogo:
    nombre: str
    ruta: str
    modelo: type[models.Model]
    con_banderas: bool = False  # ``Natural``/``Moral`` -> ``aplica_fisica``/``aplica_moral``
    digitos: int = 0  # Facturama quita el cero inicial de las unidades 05, 06 y 08
    omitir: frozenset = frozenset()


CATALOGOS = (
    # ``FiscalRegimens``: así se escribe la ruta que responde (``FiscalRegimes`` da 404).
    Catalogo("Regímenes fiscales", "Catalogs/FiscalRegimens", SatRegimenFiscal, con_banderas=True),
    # P01 "Por definir" era de CFDI 3.3: en 4.0 no existe, aunque Facturama lo siga listando.
    Catalogo("Usos de CFDI", "Catalogs/CfdiUses", SatUsoCfdi, con_banderas=True, omitir=frozenset({"P01"})),
    Catalogo("Formas de pago", "Catalogs/PaymentForms", SatFormaPago),
    Catalogo("Métodos de pago", "Catalogs/PaymentMethods", SatMetodoPago),
    Catalogo("Unidades", "Catalogs/Units", SatClaveUnidad, digitos=2),
)


class Command(BaseCommand):
    help = "Agrega las claves SAT que faltan, leídas de Facturama (simulación salvo --aplicar)"

    def add_arguments(self, parser):
        parser.add_argument("--aplicar", action="store_true", help="Guarda las claves nuevas; sin él solo reporta.")

    def handle(self, *args, aplicar=False, **options):
        self.stdout.write(f"BD: {connection.settings_dict.get('HOST') or 'local'} | Facturama: {settings.FACTURAMA_BASE_URL}")
        cliente = FacturamaClient()
        descargados = [(catalogo, self._descargar(cliente, catalogo)) for catalogo in CATALOGOS]

        with transaction.atomic():
            total = sum(self._sincronizar(catalogo, filas, aplicar) for catalogo, filas in descargados)

        if not total:
            self.stdout.write(self.style.SUCCESS("No hay claves por agregar."))
        elif aplicar:
            self.stdout.write(self.style.SUCCESS(f"{total} claves agregadas."))
        else:
            self.stdout.write(self.style.WARNING(f"Simulación: {total} claves por agregar. Usa --aplicar para guardarlas."))

    def _descargar(self, cliente, catalogo):
        """``{codigo: campos}`` del catálogo, o ``CommandError`` si la respuesta no es confiable."""
        try:
            respuesta = cliente.get(catalogo.ruta)
        except FacturamaAPIException as exc:
            raise CommandError(f"{catalogo.nombre}: {exc.message} (HTTP {exc.status_code or 'sin respuesta'})")
        if not isinstance(respuesta, list) or not respuesta:
            raise CommandError(f"{catalogo.nombre}: Facturama no devolvió una lista con claves.")

        largo = catalogo.modelo._meta.get_field("codigo").max_length
        largo_descripcion = catalogo.modelo._meta.get_field("descripcion").max_length
        filas = {}
        for fila in respuesta:
            if not isinstance(fila, dict):
                raise CommandError(f"{catalogo.nombre}: fila inesperada: {fila!r}")
            codigo = str(fila.get("Value") or "").strip()
            descripcion = str(fila.get("Name") or "").strip()
            if codigo.isdigit():
                codigo = codigo.zfill(catalogo.digitos)
            if not codigo or len(codigo) > largo or not descripcion or codigo in filas:
                raise CommandError(f"{catalogo.nombre}: clave vacía, larga, repetida o sin nombre: {fila!r}")
            campos = {"descripcion": descripcion[:largo_descripcion]}
            if catalogo.con_banderas:
                campos.update(aplica_fisica=fila.get("Natural"), aplica_moral=fila.get("Moral"))
                if not all(isinstance(campos[b], bool) for b in ("aplica_fisica", "aplica_moral")):
                    raise CommandError(f"{catalogo.nombre}: clave sin Natural/Moral: {fila!r}")
            filas[codigo] = campos
        return filas

    def _sincronizar(self, catalogo, filas, aplicar):
        existentes = dict(catalogo.modelo.objects.values_list("codigo", "activo"))
        nuevas = [
            catalogo.modelo(codigo=codigo, **campos)
            for codigo, campos in sorted(filas.items())
            if codigo not in existentes and codigo not in catalogo.omitir
        ]
        self.stdout.write(f"\n{catalogo.nombre}: {len(nuevas)} por agregar ({len(filas)} en Facturama, {len(existentes)} en la BD)")
        for obj in nuevas:
            self.stdout.write(f"  + {obj.codigo} {obj.descripcion}")
        self._nota("omitidas, no son de CFDI 4.0", catalogo.omitir & filas.keys() - existentes.keys())
        self._nota("inactivas en la BD, sin reactivar", {c for c, activo in existentes.items() if not activo and c in filas})
        self._nota("solo en la BD, sin cambios", existentes.keys() - filas.keys())
        if aplicar:
            catalogo.modelo.objects.bulk_create(nuevas, batch_size=1000)
        return len(nuevas)

    def _nota(self, texto, codigos):
        if codigos:
            self.stdout.write(f"  {texto}: {', '.join(sorted(codigos))}")
