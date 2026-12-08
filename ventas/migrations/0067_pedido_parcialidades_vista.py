"""Vista ``pedido_parcialidades`` (EC-1048): una fila por elemento de
``pedidos.programacion_conf -> 'programaciones'``, para paginar, filtrar y ordenar
``GET /ventas/pedidos/parcialidades/`` en SQL. Sólo lee ``pedidos``: no crea tabla
ni copia datos, y ``programar`` sigue escribiendo el JSON como siempre.

Por pedido, el ``LATERAL`` expande sólo sus elementos que son objeto y las funciones
de ventana (``indice``, ``total_parcialidades``, ``ultima_programacion``) corren sobre
ese pedido, así que un filtro por ``pedido_id`` se resuelve antes de expandir.
Sólo PostgreSQL (``jsonb``), como el resto del proyecto y sus pruebas
(``ERP.settings_test``).

La vista depende de ``pedidos.id`` y ``pedidos.programacion_conf``: una migración
que altere, renombre o borre esas columnas debe borrar ``pedido_parcialidades`` antes
y recrearla después (PostgreSQL rechaza ``ALTER COLUMN ... TYPE`` sobre una columna
que usa una vista).
"""

from django.db import migrations, models
import django.db.models.deletion


# ``fecha`` de una parcialidad → ``timestamptz``, o NULL si no es una fecha ISO válida:
# un valor raro (``2026-02-30T10:00``, texto libre) no debe abortar toda la consulta.
# ``programar`` sella ``timezone.now().isoformat()``, siempre con desfase; una fecha
# sin desfase (dato viejo o editado a mano) es hora de México (``TIME_ZONE``), como
# la leía el navegador, no la zona de la sesión (UTC en las conexiones de Django).
CREAR_FUNCION_FECHA = r"""
CREATE FUNCTION pedido_parcialidad_fecha(texto text) RETURNS timestamptz
LANGUAGE plpgsql STABLE AS $$
BEGIN
    IF texto IS NULL OR texto !~ '^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}' THEN
        RETURN NULL;
    END IF;
    IF texto ~ '([Zz]|[+-]\d{2}(:?\d{2})?)$' THEN
        RETURN texto::timestamptz;
    END IF;
    RETURN texto::timestamp AT TIME ZONE 'America/Mexico_City';
EXCEPTION WHEN others THEN
    RETURN NULL;
END;
$$
"""

BORRAR_FUNCION_FECHA = "DROP FUNCTION IF EXISTS pedido_parcialidad_fecha(text)"

CREAR_VISTA = r"""
CREATE VIEW pedido_parcialidades AS
SELECT
    p.id::text || '-' || e.indice::text AS id,
    p.id AS pedido_id,
    e.indice,
    e.total_parcialidades,
    e.destino,
    e.cantidad,
    e.comentarios,
    e.fecha,
    e.usuario_nombre,
    e.ultima_programacion,
    CASE WHEN e.ultima_programacion IS NOT NULL THEN e.ultima_programacion_usuario END
        AS ultima_programacion_usuario
FROM pedidos p
CROSS JOIN LATERAL (
    SELECT
        r.destino,
        r.cantidad,
        r.comentarios,
        r.fecha,
        r.usuario_nombre,
        (row_number() OVER (ORDER BY r.ord) - 1)::integer AS indice,
        (count(*) OVER ())::integer AS total_parcialidades,
        max(r.fecha) OVER () AS ultima_programacion,
        first_value(r.usuario_nombre) OVER (
            ORDER BY r.fecha DESC NULLS LAST, r.ord
            ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
        ) AS ultima_programacion_usuario
    FROM (
        SELECT
            x.ord,
            CASE WHEN jsonb_typeof(x.elem -> 'destino') = 'string' THEN x.elem ->> 'destino' END AS destino,
            -- Número, o texto numérico (``"10"``) como lo acepta ``getCantidadValue``
            -- del front; a lo más 15 dígitos enteros, para no desbordar ``bigint``.
            CASE
                WHEN jsonb_typeof(x.elem -> 'cantidad') = 'number'
                    AND abs((x.elem ->> 'cantidad')::numeric) < 1e15
                    THEN trunc((x.elem ->> 'cantidad')::numeric)::bigint
                WHEN jsonb_typeof(x.elem -> 'cantidad') = 'string'
                    AND x.elem ->> 'cantidad' ~ '^\s*-?\d{1,15}(\.\d+)?\s*$'
                    THEN trunc(btrim(x.elem ->> 'cantidad')::numeric)::bigint
            END AS cantidad,
            CASE WHEN jsonb_typeof(x.elem -> 'comentarios') = 'string'
                THEN x.elem ->> 'comentarios' ELSE '' END AS comentarios,
            CASE WHEN jsonb_typeof(x.elem -> 'fecha') = 'string'
                THEN pedido_parcialidad_fecha(x.elem ->> 'fecha') END AS fecha,
            NULLIF(btrim(CASE WHEN jsonb_typeof(x.elem -> 'usuario_nombre') = 'string'
                THEN x.elem ->> 'usuario_nombre' END), '') AS usuario_nombre
        FROM jsonb_array_elements(
            CASE WHEN jsonb_typeof(p.programacion_conf -> 'programaciones') = 'array'
                THEN p.programacion_conf -> 'programaciones' ELSE '[]'::jsonb END
        ) WITH ORDINALITY AS x(elem, ord)
        WHERE jsonb_typeof(x.elem) = 'object'
    ) r
) e
"""

BORRAR_VISTA = "DROP VIEW IF EXISTS pedido_parcialidades"


class Migration(migrations.Migration):

    dependencies = [
        ('ventas', '0066_pedido_retencion'),
    ]

    operations = [
        migrations.RunSQL(CREAR_FUNCION_FECHA, BORRAR_FUNCION_FECHA),
        migrations.RunSQL(CREAR_VISTA, BORRAR_VISTA),
        migrations.CreateModel(
            name='PedidoParcialidad',
            fields=[
                ('id', models.CharField(max_length=40, primary_key=True, serialize=False)),
                ('indice', models.IntegerField()),
                ('total_parcialidades', models.IntegerField()),
                ('destino', models.CharField(max_length=50, null=True)),
                ('cantidad', models.BigIntegerField(null=True)),
                ('comentarios', models.TextField()),
                ('fecha', models.DateTimeField(null=True)),
                ('usuario_nombre', models.TextField(null=True)),
                ('ultima_programacion', models.DateTimeField(null=True)),
                ('ultima_programacion_usuario', models.TextField(null=True)),
                ('pedido', models.ForeignKey(db_constraint=False, on_delete=django.db.models.deletion.DO_NOTHING, related_name='+', to='ventas.pedido')),
            ],
            options={
                'verbose_name': 'Parcialidad de pedido',
                'verbose_name_plural': 'Parcialidades de pedido',
                'db_table': 'pedido_parcialidades',
                'managed': False,
            },
        ),
    ]
