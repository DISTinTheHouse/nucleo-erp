"""Cifra en la base los tokens guardados en claro, o los rota a la clave nueva (#850).

``manage.py cifrar_tokens``: cifra el texto plano anterior al cifrado y vuelve a
cifrar con la primera clave de ``FIELD_ENCRYPTION_KEYS`` (rotación). Idempotente.
``--descifrar`` es el camino de reversa: deja los tokens otra vez en texto plano.
Un valor que ninguna clave abre no se toca. Lee y escribe la columna cruda, sin
pasar por el campo, para no confundir un ilegible con un vacío.
"""

from cryptography.fernet import InvalidToken
from django.apps import apps
from django.core.management.base import BaseCommand
from django.db import connection, transaction

from nucleo.cifrado import descifrar, recifrar

CAMPOS_CIFRADOS = (
    ("ia", "CloudIntegration", ("access_token", "refresh_token")),
    ("finanzas", "CuentaBancaria", ("token", "refresh_token")),
)


class Command(BaseCommand):
    help = "Cifra o rota los tokens OAuth/Open Banking guardados; --descifrar los regresa a texto plano (#850)."

    def add_arguments(self, parser):
        parser.add_argument("--descifrar", action="store_true", dest="revertir",
                            help="Camino de reversa: deja los tokens en texto plano.")
        parser.add_argument("--dry-run", action="store_true", help="Solo cuenta, no escribe.")

    def handle(self, *args, revertir=False, dry_run=False, **options):
        convertir = descifrar if revertir else recifrar
        q = connection.ops.quote_name
        for app_label, nombre, campos in CAMPOS_CIFRADOS:
            modelo = apps.get_model(app_label, nombre)
            tabla, pk = q(modelo._meta.db_table), q(modelo._meta.pk.column)
            for campo in campos:
                columna = q(modelo._meta.get_field(campo).column)
                cambios, ilegibles = [], 0
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute(
                        f"SELECT {pk}, {columna} FROM {tabla} "
                        f"WHERE {columna} IS NOT NULL AND {columna} <> '' FOR UPDATE"
                    )
                    for id_fila, crudo in cursor.fetchall():
                        try:
                            nuevo = convertir(crudo)
                        except InvalidToken:
                            ilegibles += 1
                            continue
                        if nuevo != crudo:
                            cambios.append((nuevo, id_fila))
                    if cambios and not dry_run:
                        cursor.executemany(f"UPDATE {tabla} SET {columna} = %s WHERE {pk} = %s", cambios)
                self.stdout.write(
                    f"{modelo._meta.label}.{campo}: {len(cambios)} por actualizar"
                    f"{' (dry-run)' if dry_run else ''}, {ilegibles} ilegibles sin tocar."
                )
