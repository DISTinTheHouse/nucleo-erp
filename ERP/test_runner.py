"""Runner de ``manage.py test`` (``ERP.settings_test``): ``--parallel`` reporta las fallas
aunque no se puedan serializar (#1410).

Con ``--parallel`` cada proceso manda al principal la lista de eventos de sus pruebas
con ``pickle``. Si una falla lleva algo que no se puede serializar (un ``MagicMock``,
una función local del test client como ``convert_exception_to_response.<locals>.inner``),
Django imprime un aviso y vuelve a lanzar el error, o el pool aborta toda la corrida
con ``MaybeEncodingError`` sin mostrar ninguna falla ni el resumen.

Aquí, antes de devolver los eventos, cada uno se prueba con el mismo pickler del pool;
el que no pasa se cambia por la misma falla con su traceback en texto
(``AssertionError`` si era una aserción, ``Exception`` si no). La corrida termina y
reporta la falla como en serie.
"""

import traceback
from multiprocessing.reduction import ForkingPickler

from django.test.runner import DiscoverRunner, ParallelTestSuite, RemoteTestResult, RemoteTestRunner


def _se_puede_enviar(valor):
    try:
        ForkingPickler.loads(ForkingPickler.dumps(valor))
    except Exception:
        return False
    return True


def _es_exc_info(valor):
    return isinstance(valor, tuple) and len(valor) == 3 and isinstance(valor[1], BaseException)


def falla_como_texto(err):
    """``exc_info`` con el traceback en el mensaje y sin objetos que no se serializan."""
    texto = "".join(traceback.format_exception(*err))
    tipo = AssertionError if isinstance(err[1], AssertionError) else Exception
    return tipo, tipo(f"[falla convertida a texto para --parallel, #1410]\n{texto}"), None


def evento_enviable(evento):
    """El evento tal cual si se puede enviar al proceso principal; si no, con sus
    ``exc_info`` en texto. Si aún no se puede (p. ej. un subtest con parámetros que no
    se serializan): la falla como ``addError`` de la prueba, en texto; un subtest que
    pasó se omite (``None``), su prueba igual reporta su resultado."""
    if _se_puede_enviar(evento):
        return evento
    limpio = tuple(falla_como_texto(v) if _es_exc_info(v) else v for v in evento)
    if _se_puede_enviar(limpio):
        return limpio
    nombre, indice, *resto = evento
    err = next((v for v in resto if _es_exc_info(v)), None)
    if err is None:
        if nombre == "addSubTest":
            return None
        err = (Exception, Exception(f"[evento {nombre} no serializable, #1410]"), None)
    return ("addError", indice, falla_como_texto(err))


class ResultadoRemoto(RemoteTestResult):
    """No vuelve a lanzar el error de serialización: ``RunnerRemoto`` convierte el evento."""

    def check_picklable(self, test, err):
        pass

    def check_subtest_picklable(self, test, subtest):
        pass


class RunnerRemoto(RemoteTestRunner):
    resultclass = ResultadoRemoto

    def run(self, test):
        result = super().run(test)
        enviables = (evento_enviable(evento) for evento in result.events)
        result.events = [evento for evento in enviables if evento is not None]
        return result


class SuiteParalela(ParallelTestSuite):
    runner_class = RunnerRemoto


class RunnerPruebas(DiscoverRunner):
    parallel_test_suite = SuiteParalela
