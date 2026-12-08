from datetime import date, datetime, time
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import ConfiguracionTelegram, Notificacion, PerfilUsuario, Tarea
from .services import enviar_recordatorios_tareas_telegram, generar_notificaciones_usuario


class TaskTelegramRemindersTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            username="taskowner",
            email="owner@example.com",
            password="secret",
        )
        self.perfil, _ = PerfilUsuario.objects.get_or_create(usuario=self.user)
        self.tg = ConfiguracionTelegram.objects.create(
            activo=True,
            chat_id="123456789",
            timeout_segundos=15,
        )
        self.tg.set_token("123456:TEST-TOKEN")
        self.tg.save()

    @patch("core.telegram_config.send_telegram_message", return_value=True)
    def test_morning_summary_sends_once_per_day_and_includes_overdue(self, mocked_send):
        tz = timezone.get_current_timezone()
        hoy = date(2026, 12, 8)
        Tarea.objects.create(
            usuario=self.user,
            titulo="Pagar planilla",
            fecha=date(2026, 12, 7),
            prioridad=Tarea.Prioridad.ALTA,
        )
        Tarea.objects.create(
            usuario=self.user,
            titulo="Revisar facturas",
            fecha=hoy,
            hora_programada=time(10, 0),
            recordatorio_minutos_antes=None,
        )
        Tarea.objects.create(
            usuario=self.user,
            titulo="Tarea ya lista",
            fecha=hoy,
            estado=Tarea.Estado.COMPLETADA,
        )

        # Antes de la hora del resumen (07:30): no envía resumen
        early = timezone.make_aware(datetime(2026, 12, 8, 6, 45), tz)
        res_early = enviar_recordatorios_tareas_telegram(ahora=early)
        self.assertEqual(res_early["resumenes_enviados"], 0)
        mocked_send.assert_not_called()

        # Después de las 07:30: envía resumen una vez con tareas de hoy y atrasadas
        morning = timezone.make_aware(datetime(2026, 12, 8, 7, 35), tz)
        res_morning = enviar_recordatorios_tareas_telegram(ahora=morning)
        self.assertEqual(res_morning["resumenes_enviados"], 1)
        mocked_send.assert_called_once()
        sent_text = mocked_send.call_args.args[0]
        self.assertIn("Revisar facturas · 10:00", sent_text)
        self.assertIn("Pagar planilla", sent_text)
        self.assertNotIn("Tarea ya lista", sent_text)

        # Segunda corrida el mismo día: no duplica el resumen
        later = timezone.make_aware(datetime(2026, 12, 8, 8, 0), tz)
        res_later = enviar_recordatorios_tareas_telegram(ahora=later)
        self.assertEqual(res_later["resumenes_enviados"], 0)
        self.assertEqual(mocked_send.call_count, 1)

    @patch("core.telegram_config.send_telegram_message", return_value=True)
    def test_pre_task_reminder_fires_before_hora_programada_and_resets_on_reschedule(self, mocked_send):
        tz = timezone.get_current_timezone()
        hoy = date(2026, 12, 8)
        tarea = Tarea.objects.create(
            usuario=self.user,
            titulo="Llamar al proveedor",
            fecha=hoy,
            hora_programada=time(14, 0),
            recordatorio_minutos_antes=15,
        )

        # 13:40 -> faltan 20 min, aún no toca
        too_early = timezone.make_aware(datetime(2026, 12, 8, 13, 40), tz)
        res_early = enviar_recordatorios_tareas_telegram(ahora=too_early, solo_previos=True)
        self.assertEqual(res_early["recordatorios_enviados"], 0)

        # 13:46 -> dentro de los 15 min previos: dispara aviso
        on_time = timezone.make_aware(datetime(2026, 12, 8, 13, 46), tz)
        res_hit = enviar_recordatorios_tareas_telegram(ahora=on_time, solo_previos=True)
        self.assertEqual(res_hit["recordatorios_enviados"], 1)
        self.assertIn("Llamar al proveedor", mocked_send.call_args.args[0])
        self.assertIn("14:00", mocked_send.call_args.args[0])

        tarea.refresh_from_db()
        self.assertIsNotNone(tarea.recordatorio_previo_enviado_en)

        # No repite en la siguiente corrida
        res_repeat = enviar_recordatorios_tareas_telegram(ahora=on_time, solo_previos=True)
        self.assertEqual(res_repeat["recordatorios_enviados"], 0)

        # Al reprogramar la hora desde la vista, reinicia el envío para volver a avisar
        self.client.force_login(self.user)
        resp = self.client.post(
            reverse("tarea_update", args=[tarea.pk]),
            {
                "titulo": tarea.titulo,
                "descripcion": "",
                "prioridad": tarea.prioridad,
                "fecha": "2026-12-08",
                "hora_programada": "16:00",
                "recordatorio_minutos_antes": "30",
            },
        )
        self.assertEqual(resp.status_code, 302)
        tarea.refresh_from_db()
        self.assertIsNone(tarea.recordatorio_previo_enviado_en)
        self.assertEqual(tarea.hora_programada, time(16, 0))
        self.assertEqual(tarea.recordatorio_minutos_antes, 30)

    def test_in_app_notifications_include_due_and_overdue_tasks(self):
        hoy = date(2026, 12, 8)
        tarea = Tarea.objects.create(
            usuario=self.user,
            titulo="Enviar reporte",
            fecha=hoy,
            hora_programada=time(11, 30),
        )
        generar_notificaciones_usuario(self.user, hoy=hoy)
        notif = Notificacion.objects.filter(
            usuario=self.user,
            tipo=Notificacion.Tipo.TAREA,
            leida=False,
        ).first()
        self.assertIsNotNone(notif)
        self.assertIn("Enviar reporte", notif.mensaje)
        self.assertIn("11:30", notif.mensaje)

        # Al completar la tarea, la notificación se marca leída automáticamente
        tarea.estado = Tarea.Estado.COMPLETADA
        tarea.save(update_fields=["estado"])
        generar_notificaciones_usuario(self.user, hoy=hoy)
        notif.refresh_from_db()
        self.assertTrue(notif.leida)

    @patch("core.telegram_config.send_telegram_message", return_value=True)
    def test_management_command_runs_cleanly(self, mocked_send):
        call_command("enviar_recordatorios_tareas", "--dry-run", "--usuario", self.user.username)
        mocked_send.assert_not_called()
