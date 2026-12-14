from datetime import date, datetime, time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import ConfiguracionTelegram, Notificacion, PerfilUsuario, Tarea
from .services import enviar_recordatorios_tareas_telegram, enviar_resumen_mensual_finanzas, generar_notificaciones_usuario
from .telegram_config import get_telegram_connect_url, sync_telegram_links
from organizacion.models import Tarea as OrgTarea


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
        self.assertIn("<b>Revisar facturas</b> · 10:00", sent_text)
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

    @patch("core.telegram_config._telegram_api_call")
    def test_regular_user_one_click_telegram_link_and_verify(self, mocked_api):
        regular = get_user_model().objects.create_user(
            username="ana_user",
            email="ana@example.com",
            password="secret",
        )
        perfil, _ = PerfilUsuario.objects.get_or_create(usuario=regular)

        def api_side_effect(config, method, payload=None):
            if method == "getMe":
                return {"username": "taskbudget_bot"}
            if method == "getUpdates":
                return [
                    {
                        "update_id": 501,
                        "message": {
                            "text": f"/start {perfil.telegram_link_token}",
                            "chat": {"id": 99887766},
                        },
                    }
                ]
            if method == "sendMessage":
                return {"message_id": 1}
            return {}

        mocked_api.side_effect = api_side_effect
        url = get_telegram_connect_url(regular)
        perfil.refresh_from_db()
        self.assertEqual(url, f"https://t.me/taskbudget_bot?start={perfil.telegram_link_token}")

        self.client.force_login(regular)
        verify_resp = self.client.post(reverse("perfil_telegram_verificar"))
        self.assertEqual(verify_resp.status_code, 302)

        perfil.refresh_from_db()
        self.assertEqual(perfil.telegram_chat_id, "99887766")
        self.assertEqual(perfil.telegram_link_token, "")
        self.tg.refresh_from_db()
        self.assertEqual(self.tg.last_update_id, 501)

        disconnect_resp = self.client.post(reverse("perfil_telegram_desconectar"))
        self.assertEqual(disconnect_resp.status_code, 302)
        perfil.refresh_from_db()
        self.assertEqual(perfil.telegram_chat_id, "")

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    @patch("core.telegram_config.sync_telegram_links", return_value=0)
    def test_regular_user_without_telegram_receives_email_fallback(self, _mocked_sync):
        regular = get_user_model().objects.create_user(
            username="carlos_user",
            email="carlos@example.com",
            password="secret",
        )
        tz = timezone.get_current_timezone()
        hoy = date(2026, 12, 8)
        Tarea.objects.create(
            usuario=regular,
            titulo="Pagar arriendo",
            fecha=hoy,
            hora_programada=time(10, 0),
            recordatorio_minutos_antes=15,
        )

        # 09:46 -> dispara resumen diario + aviso de 15 min antes por correo
        now = timezone.make_aware(datetime(2026, 12, 8, 9, 46), tz)
        res = enviar_recordatorios_tareas_telegram(ahora=now, usuario=regular)
        self.assertEqual(res["resumenes_enviados"], 1)
        self.assertEqual(res["recordatorios_enviados"], 1)
        self.assertEqual(res["correos_enviados"], 2)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[0].to, ["carlos@example.com"])
        self.assertIn("Pagar arriendo", mail.outbox[0].body)
        self.assertTrue(any("<table" in alt[0] for alt in mail.outbox[0].alternatives))

    @patch("core.telegram_config.sync_telegram_links", return_value=0)
    @patch("core.telegram_config.send_telegram_message", return_value=True)
    def test_organizacion_overdue_and_scheduled_tasks_trigger_reminders(self, mocked_send, _mocked_sync):
        tz = timezone.get_current_timezone()
        overdue_dt = timezone.make_aware(datetime(2026, 12, 7, 11, 19), tz)
        started_yesterday = timezone.make_aware(datetime(2026, 12, 7, 15, 0), tz)
        future_deadline = timezone.make_aware(datetime(2026, 12, 12, 23, 59), tz)
        upcoming_dt = timezone.make_aware(datetime(2026, 12, 8, 15, 0), tz)
        OrgTarea.objects.create(
            usuario=self.user,
            titulo="Sinchan",
            descripcion="Impresión 3D pendiente de entregar",
            fecha_limite=overdue_dt,
            estado=OrgTarea.Estado.BANDEJA,
        )
        OrgTarea.objects.create(
            usuario=self.user,
            titulo="Tesis en curso",
            inicio_planificado=started_yesterday,
            fecha_planificada=started_yesterday.date(),
            fin_planificado=future_deadline,
            fecha_limite=future_deadline,
            estado=OrgTarea.Estado.EN_PROGRESO,
        )
        org_upcoming = OrgTarea.objects.create(
            usuario=self.user,
            titulo="Entregar pedido",
            descripcion="Empacar y coordinar envío",
            inicio_planificado=upcoming_dt,
            estado=OrgTarea.Estado.EN_PROGRESO,
            recordatorio_minutos_antes=15,
        )

        # 14:46 -> resumen diario incluye "Sinchan" en Vencidas, "Tesis en curso" en En curso, y aviso previo de "Entregar pedido"
        now = timezone.make_aware(datetime(2026, 12, 8, 14, 46), tz)
        res = enviar_recordatorios_tareas_telegram(ahora=now, usuario=self.user)
        self.assertEqual(res["resumenes_enviados"], 1)
        self.assertEqual(res["recordatorios_enviados"], 1)
        messages_sent = [call.args[0] for call in mocked_send.call_args_list]
        summary_msg = next(msg for msg in messages_sent if "Tareas pendientes" in msg)
        self.assertIn("🔴 Vencidas", summary_msg)
        self.assertIn("⏳ En curso", summary_msg)
        self.assertLess(summary_msg.index("Sinchan"), summary_msg.index("⏳ En curso"))
        self.assertGreater(summary_msg.index("Tesis en curso"), summary_msg.index("⏳ En curso"))
        self.assertIn("<b>Sinchan</b>", summary_msg)
        self.assertIn(">Abrir</a>", summary_msg)
        self.assertTrue(any("Entregar pedido" in msg and "Inicio:" in msg and "Avance: 50%" in msg and "Detalle: Empacar" in msg and f"/organizacion/tareas/{org_upcoming.pk}/" in msg for msg in messages_sent))
        org_upcoming.refresh_from_db()
        self.assertIsNotNone(org_upcoming.recordatorio_previo_enviado_en)

    @patch("core.telegram_config.send_telegram_message", return_value=True)
    def test_monthly_closing_summary_sends_once_per_closed_month(self, mocked_send):
        from .models import Categoria, CuentaFinanciera, MetodoPago, MovimientoFinanciero

        cat = Categoria.objects.create(usuario=self.user, nombre="Comida", tipo=Categoria.Tipo.FINANZAS)
        cuenta = CuentaFinanciera.objects.create(usuario=self.user, nombre="Banco", saldo_inicial="500.00")
        metodo = MetodoPago.objects.create(usuario=self.user, nombre="Débito", tipo=MetodoPago.Tipo.DEBITO)
        MovimientoFinanciero.objects.create(
            usuario=self.user,
            tipo=MovimientoFinanciero.Tipo.INGRESO,
            cuenta=cuenta,
            metodo_pago=metodo,
            concepto="Sueldo",
            monto="1200.00",
            fecha=date(2026, 11, 5),
            estado=MovimientoFinanciero.Estado.CONFIRMADO,
        )
        MovimientoFinanciero.objects.create(
            usuario=self.user,
            tipo=MovimientoFinanciero.Tipo.GASTO,
            categoria=cat,
            cuenta=cuenta,
            metodo_pago=metodo,
            concepto="Supermercado",
            monto="300.00",
            fecha=date(2026, 11, 10),
            estado=MovimientoFinanciero.Estado.CONFIRMADO,
        )

        tz = timezone.get_current_timezone()
        dec_1 = timezone.make_aware(datetime(2026, 12, 1, 8, 0), tz)
        res1 = enviar_resumen_mensual_finanzas(ahora=dec_1, usuario=self.user)
        self.assertEqual(res1["resumenes_enviados"], 1)
        sent = mocked_send.call_args.args[0]
        self.assertIn("2026-11", sent)
        self.assertIn("$1200.00", sent)
        self.assertIn("Comida ($300.00)", sent)

        # Segunda corrida en el mismo mes no duplica
        res2 = enviar_resumen_mensual_finanzas(ahora=dec_1, usuario=self.user)
        self.assertEqual(res2["resumenes_enviados"], 0)
