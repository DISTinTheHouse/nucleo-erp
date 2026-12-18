"""Productos y variantes repetidos de una empresa.

Uso::

    python manage.py diagnosticar_duplicados --empresa LAZZAR                        # sólo lee
    python manage.py diagnosticar_duplicados --empresa LAZZAR --dar-de-baja          # simula la baja
    python manage.py diagnosticar_duplicados --empresa LAZZAR --dar-de-baja --aplicar

Sin ``--dar-de-baja`` corre en una transacción ``READ ONLY``: no puede escribir. Con
``--dar-de-baja`` marca ``activo=False`` (reversible) sólo en los productos que propone el
diagnóstico (``catalogo/duplicados.py``): activos sobrantes de un código repetido que no
tienen ningún uso. Nunca borra renglones. Sin ``--aplicar`` lo revierte. En producción
lo corren las tareas ``diagnosticar_duplicados``, ``dar_de_baja_duplicados`` y
``dar_de_baja_duplicados_aplicar`` de ``.github/workflows/vercel.yml``.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from auditoria.models import AuditoriaEvento
from catalogo.carga_materia_prima import TABLAS_PROTEGIDAS
from catalogo.duplicados import DiagnosticoDuplicados, huella_ids, variantes_duplicadas_de_producto
from catalogo.management.commands.cargar_materia_prima import resolver_empresa
from catalogo.models import Producto, ProductoVariante


class _Revertir(Exception):
    pass


def _conteos(empresa):
    from django.apps import apps

    conteos = {f"{app}.{modelo}": apps.get_model(app, modelo).objects.count() for app, modelo in TABLAS_PROTEGIDAS}
    conteos["productos de la empresa"] = Producto.objects.filter(empresa=empresa).count()
    conteos["productos activos de la empresa"] = Producto.objects.filter(empresa=empresa, activo=True).count()
    conteos["variantes de la empresa"] = ProductoVariante.objects.filter(empresa=empresa).count()
    conteos["variantes activas de la empresa"] = ProductoVariante.objects.filter(empresa=empresa, activo=True).count()
    return conteos


class Command(BaseCommand):
    help = "Diagnóstico de productos y variantes repetidos (sólo lectura); con --dar-de-baja, baja de los sobrantes sin uso."

    def add_arguments(self, parser):
        parser.add_argument("--empresa", required=True, help="Código, nombre comercial o razón social de la empresa.")
        parser.add_argument("--dar-de-baja", action="store_true", help="Da de baja los sobrantes sin uso (simula sin --aplicar).")
        parser.add_argument("--aplicar", action="store_true", help="Con --dar-de-baja, guarda la baja.")
        parser.add_argument(
            "--baja-variantes-duplicadas", action="store_true",
            help="Da de baja (activo=False) las variantes sin uso cuyo SKU es el código de un producto activo "
            "(el artículo registrado como producto y como variante). Simula sin --aplicar.",
        )
        parser.add_argument(
            "--solo-huella",
            help="Con --baja-variantes-duplicadas: huella (sha256) de la lista aprobada; si no coincide, no se guarda nada.",
        )
        parser.add_argument(
            "--solo-ids",
            help="Con --dar-de-baja: ids aprobados, separados por coma. Si la baja calculada no es exactamente "
            "esa lista, no se guarda nada.",
        )

    def handle(self, *args, **options):
        empresa, como = resolver_empresa(options["empresa"])
        if options["aplicar"] and not (options["dar_de_baja"] or options["baja_variantes_duplicadas"]):
            raise CommandError("--aplicar sólo va con --dar-de-baja o --baja-variantes-duplicadas.")
        if options["baja_variantes_duplicadas"]:
            self.empresa = empresa
            return self._baja_variantes(options)
        self.empresa = empresa
        self.esperados = None
        if options.get("solo_ids") is not None:
            try:
                self.esperados = {int(x) for x in options["solo_ids"].replace(" ", "").split(",") if x}
            except ValueError as exc:
                raise CommandError(f"--solo-ids inválido: {options['solo_ids']!r}") from exc
            if not self.esperados:
                raise CommandError("--solo-ids vacío: hay que dar la lista de ids aprobados.")
        # Las características de la transacción sólo se fijan si la abre este comando (dentro
        # de otra, p. ej. en pruebas, no le toca cambiarlas).
        propia = not connection.in_atomic_block
        if not options["dar_de_baja"]:
            with transaction.atomic():
                if propia:
                    with connection.cursor() as cursor:
                        cursor.execute("SET TRANSACTION READ ONLY")
                diag = DiagnosticoDuplicados(empresa).calcular()
            self._imprimir(diag, como, "DIAGNÓSTICO (sólo lectura)")
            return
        resultado = {}
        try:
            with transaction.atomic():
                if propia:
                    with connection.cursor() as cursor:
                        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                diag = DiagnosticoDuplicados(empresa).calcular()
                resultado = self._dar_de_baja(diag)
                if resultado["fallas"] or not options["aplicar"]:
                    raise _Revertir
        except _Revertir:
            pass
        modo = "BAJA APLICADA" if options["aplicar"] and not resultado["fallas"] else "SIMULACIÓN DE BAJA (se revirtió)"
        self._imprimir(diag, como, modo, resultado)
        if resultado["fallas"]:
            raise CommandError(f"No se guardó nada: {len(resultado['fallas'])} falla(s) en la verificación.")
        if options["aplicar"]:
            despues = Producto.objects.filter(pk__in=resultado["ids"], activo=True).count()
            if despues:
                raise CommandError(f"Verificación posterior: {despues} productos siguen activos.")
            self.stdout.write(self.style.SUCCESS(f"BAJA APLICADA Y VERIFICADA: {len(resultado['ids'])} productos."))
        else:
            self.stdout.write(self.style.WARNING("SIMULACIÓN: todo se revirtió; no se guardó nada."))

    def _baja_variantes(self, options):
        empresa, w = self.empresa, self.stdout.write
        huella_aprobada = options.get("solo_huella")
        if options["aplicar"] and not huella_aprobada:
            raise CommandError("Para aplicar hace falta --solo-huella con la huella de la lista aprobada.")
        resultado = {"fallas": []}
        propia = not connection.in_atomic_block
        try:
            with transaction.atomic():
                if propia:  # conteos antes/después de una sola foto
                    with connection.cursor() as cursor:
                        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                lista = variantes_duplicadas_de_producto(empresa)
                ids = [v.pk for v, _ in lista]
                huella = huella_ids(ids)
                resultado.update(lista=lista, ids=ids, huella=huella)
                if huella_aprobada and huella != huella_aprobada:
                    resultado["fallas"].append(f"la lista calculada ({len(ids)}, huella {huella}) no es la aprobada ({huella_aprobada})")
                    raise _Revertir
                antes = _conteos(empresa)
                cambiadas = ProductoVariante.objects.filter(pk__in=ids, empresa=empresa, activo=True).update(activo=False)
                AuditoriaEvento.objects.create(
                    empresa=empresa, modulo="catalogo", accion="UPDATE", tabla="productos_variantes",
                    antes_json={"activo": True, "variantes": ids},
                    despues_json={
                        "proceso": "diagnosticar_duplicados --baja-variantes-duplicadas",
                        "motivo": "baja temporal: el artículo opera como producto propio; se reactivan al migrar "
                                  "la materia prima a raíz + variante",
                        "activo": False, "huella": huella, "variantes": ids,
                        "skus": [v.sku for v, _ in lista],
                    },
                )
                despues = _conteos(empresa)
                esperado = dict(antes)
                esperado["variantes activas de la empresa"] -= len(ids)
                if cambiadas != len(ids):
                    resultado["fallas"].append(f"se esperaban {len(ids)} bajas y cambiaron {cambiadas}")
                if ProductoVariante.objects.filter(pk__in=ids, activo=True).exists():
                    resultado["fallas"].append("hay variantes de la lista que siguen activas")
                for k in antes:
                    if despues[k] != esperado[k]:
                        resultado["fallas"].append(f"{k}: {antes[k]} -> {despues[k]} (esperado {esperado[k]})")
                resultado.update(antes=antes, despues=despues, esperado=esperado)
                if resultado["fallas"] or not options["aplicar"]:
                    raise _Revertir
        except _Revertir:
            pass
        aplicado = options["aplicar"] and not resultado["fallas"]
        w("=" * 100)
        w(f"BAJA TEMPORAL DE VARIANTES DUPLICADAS — {'APLICADA' if aplicado else 'SIMULACIÓN (se revirtió)'}")
        w(f"Empresa: id {empresa.pk} codigo={empresa.codigo!r} razon_social={empresa.razon_social!r}")
        w(f"Variantes: {len(resultado.get('ids', []))} | huella: {resultado.get('huella')}")
        for v, productos in resultado.get("lista", []):
            w(
                f"  variante id {v.pk} {v.sku!r} de {v.producto.cod_proscai!r} (id {v.producto_id}) color={v.color.nombre} "
                f"| producto activo con ese código: {[p.pk for p in productos]}"
            )
        for k in resultado.get("antes", {}):
            w(f"  {k}: {resultado['antes'][k]} -> {resultado['despues'][k]} (esperado {resultado['esperado'][k]})")
        for f in resultado["fallas"]:
            w(f"  FALLA: {f}")
        w("=" * 100)
        if resultado["fallas"]:
            raise CommandError(f"No se guardó nada: {len(resultado['fallas'])} falla(s).")
        if aplicado:
            if ProductoVariante.objects.filter(pk__in=resultado["ids"], activo=True).exists():
                raise CommandError("Verificación posterior: hay variantes de la lista que siguen activas.")
            w(self.style.SUCCESS(f"BAJA APLICADA Y VERIFICADA: {len(resultado['ids'])} variantes."))
        else:
            w(self.style.WARNING("SIMULACIÓN: todo se revirtió; no se guardó nada."))

    def _dar_de_baja(self, diag):
        empresa = self.empresa
        grupos = [g for g in diag.grupos_productos if g.estado == "baja propuesta" and g.bajas]
        ids = sorted(p.pk for g in grupos for p in g.bajas)
        conserva = sorted(g.conserva.pk for g in grupos)
        if self.esperados is not None and set(ids) != self.esperados:
            return {
                "ids": ids, "conserva": conserva, "antes": {}, "despues": {}, "esperado": {},
                "fallas": [f"la baja calculada {ids} no es la aprobada {sorted(self.esperados)}"],
            }
        antes = _conteos(empresa)
        cambiados = Producto.objects.filter(pk__in=ids, empresa=empresa, activo=True).update(
            activo=False, updated_at=timezone.now()
        )
        AuditoriaEvento.objects.create(
            empresa=empresa, modulo="catalogo", accion="UPDATE", tabla="productos",
            antes_json={"activo": True, "productos": ids},
            despues_json={
                "proceso": "diagnosticar_duplicados --dar-de-baja",
                "activo": False,
                "productos": ids,
                "se_conservan": conserva,
                "grupos": {g.valor: {"conserva": g.conserva.pk, "baja": [p.pk for p in g.bajas]} for g in grupos},
            },
        )
        despues = _conteos(empresa)
        fallas = []
        if cambiados != len(ids):
            fallas.append(f"se esperaban {len(ids)} bajas y cambiaron {cambiados}")
        if Producto.objects.filter(pk__in=ids, activo=True).exists():
            fallas.append("hay productos de la lista que siguen activos")
        if Producto.objects.filter(pk__in=conserva, activo=True).count() != len(conserva):
            fallas.append("algún producto que se conserva no quedó activo")
        esperado = dict(antes)
        esperado["productos activos de la empresa"] -= len(ids)
        for k in antes:
            if despues[k] != esperado[k]:
                fallas.append(f"{k}: {antes[k]} -> {despues[k]} (esperado {esperado[k]})")
        return {"ids": ids, "conserva": conserva, "antes": antes, "despues": despues, "esperado": esperado, "fallas": fallas}

    # ------------------------------------------------------------ salida

    def _imprimir(self, diag, como, modo, resultado=None):
        w = self.stdout.write
        e = self.empresa
        w("=" * 100)
        w(f"PRODUCTOS Y VARIANTES REPETIDOS — {modo}")
        w(f"Empresa: id {e.pk} codigo={e.codigo!r} razon_social={e.razon_social!r} (por {como})")
        w("-" * 100)
        w("RESUMEN")
        for k, v in diag.totales.items():
            w(f"  {k}: {v}")
        for estado in ("baja propuesta", "fusionar a mano", "tipos distintos", "resuelto", "informativo"):
            grupos = [g for g in diag.grupos_productos if g.estado == estado]
            w("-" * 100)
            w(f"PRODUCTOS — {estado.upper()} ({len(grupos)})")
            for g in grupos:
                extra = ""
                if g.conserva is not None and estado == "baja propuesta":
                    extra = f" | se conserva id {g.conserva.pk} | baja: {[p.pk for p in g.bajas] or 'ninguna (los demás tienen uso)'}"
                w(f"  [{g.criterio}] {g.valor!r}{extra}")
                for r in g.registros:
                    p = r.obj
                    uso = ", ".join(f"{k}={n}" for k, n in sorted(r.uso.items())) or "sin uso"
                    w(
                        f"    id {p.pk} | {p.cod_proscai!r} | {p.nombre} | activo={p.activo} | "
                        f"tipo={getattr(p.tipo, 'codigo', None)} | categoria={getattr(p.categoria_producto, 'nombre', None)} | "
                        f"alta={p.created_at:%Y-%m-%d} | existencia={diag.cantidades_p.get(p.pk, 0)} | uso: {uso}"
                    )
        w("-" * 100)
        w(f"CÓDIGOS QUE SON PRODUCTO Y VARIANTE A LA VEZ ({len(diag.producto_y_variante)})")
        for rp, rv in diag.producto_y_variante:
            p, v = rp.obj, rv.obj
            uso_p = ", ".join(f"{k}={n}" for k, n in sorted(rp.uso.items())) or "sin uso"
            uso_v = ", ".join(f"{k}={n}" for k, n in sorted(rv.uso.items())) or "sin uso"
            w(
                f"  {p.cod_proscai!r} | producto id {p.pk} activo={p.activo} tipo={getattr(p.tipo, 'codigo', None)} "
                f"alta={p.created_at:%Y-%m-%d} existencia={diag.cantidades_p.get(p.pk, 0)} uso: {uso_p} || "
                f"variante id {v.pk} de {v.producto.cod_proscai!r} (id {v.producto_id}) activo={v.activo} "
                f"existencia={diag.cantidades_v.get(v.pk, 0)} uso: {uso_v}"
            )
        w("-" * 100)
        w(f"VARIANTES REPETIDAS ({len(diag.grupos_variantes)})")
        for g in diag.grupos_variantes:
            w(f"  [{g.criterio}] {g.valor!r}")
            for r in g.registros:
                v = r.obj
                uso = ", ".join(f"{k}={n}" for k, n in sorted(r.uso.items())) or "sin uso"
                w(
                    f"    id {v.pk} | sku={v.sku!r} | producto id {v.producto_id} {v.producto.cod_proscai!r} | "
                    f"color={v.color.nombre} | talla={getattr(v.talla, 'nombre', None)} | activo={v.activo} | uso: {uso}"
                )
        if diag.no_contadas:
            w("-" * 100)
            w(f"RELACIONES QUE NO SE PUDIERON CONTAR ({len(diag.no_contadas)})")
            for t in diag.no_contadas:
                w(f"  {t}")
        if resultado:
            w("-" * 100)
            w(f"BAJA: {len(resultado['ids'])} productos -> activo=False; se conservan {len(resultado['conserva'])}")
            w(f"  ids dados de baja: {resultado['ids']}")
            for k in resultado["antes"]:
                w(f"  {k}: {resultado['antes'][k]} -> {resultado['despues'][k]} (esperado {resultado['esperado'][k]})")
            for f in resultado["fallas"]:
                w(f"  FALLA: {f}")
        w("=" * 100)
