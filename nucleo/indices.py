"""Índices que sólo existen en PostgreSQL.

Los índices del buscador global son de EXPRESIÓN con opclass
(``OpClass(Upper("col"), name="text_pattern_ops" | "gin_trgm_ops")``): en
PostgreSQL son los que sirven a ``UPPER("col"::text) LIKE UPPER(%s)``, que es como
Django compila ``istartswith``/``icontains``. SQLite no
conoce los opclasses y el DDL revienta (``near "text_pattern_ops": syntax error``).
Con un campo simple Django descarta el opclass en SQLite; con una expresión, no.

La guarda vive en el ÍNDICE, no en la operación de migración, para que cubra todos
los caminos por los que el schema editor emite su DDL: ``AddIndex``/``RemoveIndex``
que genere ``makemigrations`` en el futuro, el ``CreateModel`` y la reconstrucción
de tablas de SQLite (``_remake_table``, que recrea los ``Meta.indexes``). Un
``RenameIndex`` en SQLite (``can_rename_index = False``) se ejecuta como
``remove_index`` + ``add_index``, que pasan por aquí; en PostgreSQL es un
``ALTER INDEX ... RENAME`` sobre un índice que sí existe.

Fuera de PostgreSQL ``create_sql``/``remove_sql`` devuelven una sentencia VACÍA, no
``None``: ``BaseDatabaseSchemaEditor.execute()`` hace ``str(sql)`` sin comprobar
nada, así que ``None`` se ejecutaría como el texto ``"None"``. Una sentencia vacía
es un no-op en el driver.

``sin_acentos`` es la expresión de las búsquedas sin acentos (#1833): la usan el
índice y el filtro, que deben ser idénticos para que el planner use el índice.
"""

from django.contrib.postgres.indexes import GinIndex
from django.db import models
from django.db.backends.ddl_references import Statement
from django.db.models.functions import Upper

# Lo que ``sin_acentos`` cambia, letra por letra: vocales con acento o diéresis y la
# eñe, en mayúsculas y minúsculas (``UPPER`` de PostgreSQL sólo sube las acentuadas
# con un locale UTF-8; con C/POSIX las deja igual y aquí se cambian de todos modos).
SIN_ACENTOS_DESDE = "ÁÉÍÓÚÜÑáéíóúüñ"
SIN_ACENTOS_HACIA = "AEIOUUNAEIOUUN"


def sin_acentos(expresion):
    """``TRANSLATE(UPPER(expresion), 'ÁÉÍÓÚÜÑáéíóúüñ', 'AEIOUUNAEIOUUN')``: texto en
    mayúsculas sin acentos y con la ñ como n, sin la extensión ``unaccent`` (#1833).
    ``UPPER`` y ``TRANSLATE`` son ``IMMUTABLE`` nativas: la misma expresión sirve para
    un índice GIN trigram y para el filtro, en los dos lados del ``LIKE``.

    ``Func`` + ``Value`` y no una subclase con las constantes adentro: la migración del
    índice guarda los literales y, si cambian, ``makemigrations --check`` lo detecta."""
    return models.Func(
        Upper(expresion), models.Value(SIN_ACENTOS_DESDE), models.Value(SIN_ACENTOS_HACIA),
        function="TRANSLATE", output_field=models.TextField(),
    )


def _es_postgres(schema_editor):
    return schema_editor.connection.vendor == "postgresql"


def _sentencia_vacia():
    return Statement("")


class _SoloPostgresMixin:
    def create_sql(self, model, schema_editor, using="", **kwargs):
        if not _es_postgres(schema_editor):
            return _sentencia_vacia()
        return super().create_sql(model, schema_editor, using=using, **kwargs)

    def remove_sql(self, model, schema_editor, **kwargs):
        if not _es_postgres(schema_editor):
            return _sentencia_vacia()
        return super().remove_sql(model, schema_editor, **kwargs)


class IndexSoloPostgres(_SoloPostgresMixin, models.Index):
    """``models.Index`` (btree) que no emite DDL fuera de PostgreSQL."""


class GinIndexSoloPostgres(_SoloPostgresMixin, GinIndex):
    """``GinIndex`` que no emite DDL fuera de PostgreSQL."""
