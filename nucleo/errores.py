"""Errores de renglón con la forma de DRF 3.18 (#1589, #1590).

Desde DRF 3.18 (``LIST_SERIALIZER_ERRORS_AS_DICT``), cuando falla un renglón de un
anidado ``many=True`` el error llega como ``{"<campo>": {<i>: {"<subcampo>": ["msg"]}}}``:
solo los renglones con error, índice desde 0 (entero en Python, texto en el JSON) y cada
mensaje en lista.
Las validaciones hechas a mano deben emitir la misma forma, para que un campo no tenga
dos formas según qué regla falló.
"""


def errores_por_renglon(errores):
    """``{<i>: {"<subcampo>": ["msg"]}}`` con solo los renglones que fallan.

    ``errores``: lista posicional (``{}`` en los renglones sin error) o ``{i: {...}}``.
    Un mensaje suelto se envuelve en lista."""
    pares = errores.items() if isinstance(errores, dict) else enumerate(errores)
    return {
        int(i): {campo: (msg if isinstance(msg, list) else [msg]) for campo, msg in error.items()}
        for i, error in pares
        if error
    }
