from django.apps import AppConfig


class CatalogoConfig(AppConfig):
    name = 'catalogo'

    def ready(self):
        from django.db.models.signals import post_delete, post_save

        from catalogo.tallas import olvidar_orden_tallas

        # El orden canónico de tallas va en caché (``catalogo.tallas.orden_tallas``).
        post_save.connect(olvidar_orden_tallas, sender="catalogo.Talla", dispatch_uid="olvidar_orden_tallas_save")
        post_delete.connect(olvidar_orden_tallas, sender="catalogo.Talla", dispatch_uid="olvidar_orden_tallas_delete")
