from datetime import time

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from core.services import enviar_recordatorios_tareas_telegram


class Command(BaseCommand):
    help = "Envía por Telegram el resumen matutino de tareas y los recordatorios previos a hora_programada."

    def add_arguments(self, parser):
        parser.add_argument("--usuario", help="Username del usuario para limitar el envío.")
        parser.add_argument(
            "--hora-resumen",
            default="07:30",
            help="Hora mínima local (HH:MM) a partir de la cual se envía el resumen diario. Por defecto 07:30.",
        )
        parser.add_argument(
            "--ventana-minutos",
            type=int,
            default=15,
            help="Margen en minutos después de hora_programada para no perder avisos si el cron se retrasa.",
        )
        parser.add_argument("--solo-resumen", action="store_true", help="Enviar únicamente el resumen diario.")
        parser.add_argument("--solo-previos", action="store_true", help="Enviar únicamente avisos previos por hora.")
        parser.add_argument("--dry-run", action="store_true", help="Simular el envío sin mandar mensajes ni marcar enviados.")

    def handle(self, *args, **options):
        try:
            hora_resumen = time.fromisoformat(options["hora_resumen"])
        except ValueError as exc:
            raise CommandError("--hora-resumen debe tener formato HH:MM.") from exc

        usuario = None
        if options["usuario"]:
            User = get_user_model()
            try:
                usuario = User.objects.get(username=options["usuario"])
            except User.DoesNotExist as exc:
                raise CommandError("No existe un usuario con ese username.") from exc

        resultado = enviar_recordatorios_tareas_telegram(
            usuario=usuario,
            hora_resumen=hora_resumen,
            ventana_minutos=options["ventana_minutos"],
            solo_resumen=options["solo_resumen"],
            solo_previos=options["solo_previos"],
            dry_run=options["dry_run"],
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"Resúmenes enviados: {resultado['resumenes_enviados']}. "
                f"Recordatorios previos enviados: {resultado['recordatorios_enviados']}. "
                f"Errores: {resultado['errores']}."
            )
        )
