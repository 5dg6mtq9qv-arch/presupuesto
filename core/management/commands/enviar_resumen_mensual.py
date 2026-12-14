from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from core.services import enviar_resumen_mensual_finanzas


class Command(BaseCommand):
    help = "Envía el resumen financiero de cierre del mes anterior por Telegram o correo."

    def add_arguments(self, parser):
        parser.add_argument("--usuario", help="Username del usuario para limitar el envío.")
        parser.add_argument("--dry-run", action="store_true", help="Simular el envío sin enviar mensajes ni marcar enviados.")

    def handle(self, *args, **options):
        usuario = None
        if options["usuario"]:
            User = get_user_model()
            try:
                usuario = User.objects.get(username=options["usuario"])
            except User.DoesNotExist as exc:
                raise CommandError("No existe un usuario con ese username.") from exc

        resultado = enviar_resumen_mensual_finanzas(
            usuario=usuario,
            dry_run=options["dry_run"],
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"Resúmenes mensuales enviados: {resultado['resumenes_enviados']}. "
                f"Por correo: {resultado['correos_enviados']}. "
                f"Errores: {resultado['errores']}."
            )
        )
