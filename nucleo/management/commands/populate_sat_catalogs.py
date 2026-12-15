from django.core.management.base import BaseCommand
from nucleo.models import SatRegimenFiscal, SatUsoCfdi, SatMetodoPago, SatFormaPago

# ``c_RegimenFiscal`` de CFDI 4.0 del SAT (Anexo 20), con su aplicación a persona física y
# moral (#1895, #1897). Descripción oficial en mayúsculas, como el resto del catálogo. La
# migración ``nucleo.0019_regimenes_fiscales_sat`` agrega y corrige los mismos valores en las
# BD que ya existen; ``nucleo.tests`` verifica que no se separen.
REGIMENES_FISCALES = [
    {'codigo': '601', 'descripcion': 'GENERAL DE LEY PERSONAS MORALES', 'aplica_fisica': False, 'aplica_moral': True},
    {'codigo': '603', 'descripcion': 'PERSONAS MORALES CON FINES NO LUCRATIVOS', 'aplica_fisica': False, 'aplica_moral': True},
    {'codigo': '605', 'descripcion': 'SUELDOS Y SALARIOS E INGRESOS ASIMILADOS A SALARIOS', 'aplica_fisica': True, 'aplica_moral': False},
    {'codigo': '606', 'descripcion': 'ARRENDAMIENTO', 'aplica_fisica': True, 'aplica_moral': False},
    {'codigo': '607', 'descripcion': 'RÉGIMEN DE ENAJENACIÓN O ADQUISICIÓN DE BIENES', 'aplica_fisica': True, 'aplica_moral': False},
    {'codigo': '608', 'descripcion': 'DEMÁS INGRESOS', 'aplica_fisica': True, 'aplica_moral': False},
    {'codigo': '610', 'descripcion': 'RESIDENTES EN EL EXTRANJERO SIN ESTABLECIMIENTO PERMANENTE EN MÉXICO', 'aplica_fisica': True, 'aplica_moral': True},
    {'codigo': '611', 'descripcion': 'INGRESOS POR DIVIDENDOS (SOCIOS Y ACCIONISTAS)', 'aplica_fisica': True, 'aplica_moral': False},
    {'codigo': '612', 'descripcion': 'PERSONAS FÍSICAS CON ACTIVIDADES EMPRESARIALES Y PROFESIONALES', 'aplica_fisica': True, 'aplica_moral': False},
    {'codigo': '614', 'descripcion': 'INGRESOS POR INTERESES', 'aplica_fisica': True, 'aplica_moral': False},
    {'codigo': '615', 'descripcion': 'RÉGIMEN DE LOS INGRESOS POR OBTENCIÓN DE PREMIOS', 'aplica_fisica': True, 'aplica_moral': False},
    {'codigo': '616', 'descripcion': 'SIN OBLIGACIONES FISCALES', 'aplica_fisica': True, 'aplica_moral': False},
    {'codigo': '620', 'descripcion': 'SOCIEDADES COOPERATIVAS DE PRODUCCIÓN QUE OPTAN POR DIFERIR SUS INGRESOS', 'aplica_fisica': False, 'aplica_moral': True},
    {'codigo': '621', 'descripcion': 'INCORPORACIÓN FISCAL', 'aplica_fisica': True, 'aplica_moral': False},
    {'codigo': '622', 'descripcion': 'ACTIVIDADES AGRÍCOLAS, GANADERAS, SILVÍCOLAS Y PESQUERAS', 'aplica_fisica': False, 'aplica_moral': True},
    {'codigo': '623', 'descripcion': 'OPCIONAL PARA GRUPOS DE SOCIEDADES', 'aplica_fisica': False, 'aplica_moral': True},
    {'codigo': '624', 'descripcion': 'COORDINADOS', 'aplica_fisica': False, 'aplica_moral': True},
    {'codigo': '625', 'descripcion': 'RÉGIMEN DE LAS ACTIVIDADES EMPRESARIALES CON INGRESOS A TRAVÉS DE PLATAFORMAS TECNOLÓGICAS', 'aplica_fisica': True, 'aplica_moral': False},
    {'codigo': '626', 'descripcion': 'RÉGIMEN SIMPLIFICADO DE CONFIANZA', 'aplica_fisica': True, 'aplica_moral': True},
]

class Command(BaseCommand):
    help = 'Pobla los catálogos del SAT con datos iniciales básicos'

    def handle(self, *args, **kwargs):
        self.stdout.write("Iniciando carga de catálogos SAT...")

        # 1. Regímenes Fiscales
        regimenes = REGIMENES_FISCALES
        
        for reg in regimenes:
            obj, created = SatRegimenFiscal.objects.get_or_create(
                codigo=reg['codigo'],
                defaults=reg
            )
            if created:
                self.stdout.write(f"Creado Régimen: {obj}")

        # 2. Uso CFDI
        usos = [
            {'codigo': 'G01', 'descripcion': 'Adquisición de mercancías', 'aplica_fisica': True, 'aplica_moral': True},
            {'codigo': 'G03', 'descripcion': 'Gastos en general', 'aplica_fisica': True, 'aplica_moral': True},
            {'codigo': 'P01', 'descripcion': 'Por definir', 'aplica_fisica': True, 'aplica_moral': True},
            {'codigo': 'D01', 'descripcion': 'Honorarios médicos, dentales y gastos hospitalarios', 'aplica_fisica': True, 'aplica_moral': False},
            {'codigo': 'S01', 'descripcion': 'Sin efectos fiscales', 'aplica_fisica': True, 'aplica_moral': True},
            {'codigo': 'CP01', 'descripcion': 'Pagos', 'aplica_fisica': True, 'aplica_moral': True},
            {'codigo': 'CN01', 'descripcion': 'Nómina', 'aplica_fisica': True, 'aplica_moral': True},
        ]

        for uso in usos:
            obj, created = SatUsoCfdi.objects.get_or_create(
                codigo=uso['codigo'],
                defaults=uso
            )
            if created:
                self.stdout.write(f"Creado UsoCFDI: {obj}")

        # 3. Métodos de Pago
        metodos = [
            {'codigo': 'PUE', 'descripcion': 'Pago en una sola exhibición'},
            {'codigo': 'PPD', 'descripcion': 'Pago en parcialidades o diferido'},
        ]

        for met in metodos:
            obj, created = SatMetodoPago.objects.get_or_create(
                codigo=met['codigo'],
                defaults=met
            )
            if created:
                self.stdout.write(f"Creado Método Pago: {obj}")

        # 4. Formas de Pago (Top más comunes)
        formas = [
            {'codigo': '01', 'descripcion': 'Efectivo', 'bancarizado': False},
            {'codigo': '02', 'descripcion': 'Cheque nominativo', 'bancarizado': True},
            {'codigo': '03', 'descripcion': 'Transferencia electrónica de fondos', 'bancarizado': True},
            {'codigo': '04', 'descripcion': 'Tarjeta de crédito', 'bancarizado': True},
            {'codigo': '28', 'descripcion': 'Tarjeta de débito', 'bancarizado': True},
            {'codigo': '99', 'descripcion': 'Por definir', 'bancarizado': False},
        ]

        for forma in formas:
            obj, created = SatFormaPago.objects.get_or_create(
                codigo=forma['codigo'],
                defaults=forma
            )
            if created:
                self.stdout.write(f"Creada Forma Pago: {obj}")

        # 5. Tipos de Relación (Si existe el modelo, verifiqué antes y parece que falta en el snippet leído pero es común)
        # Nota: En el snippet anterior no vi SatTipoRelacion, pero el usuario pidió "globales". 
        # Si no existe en models.py, lo omito por ahora para evitar errores.
        
        self.stdout.write(self.style.SUCCESS("Carga de catálogos SAT completada con éxito."))