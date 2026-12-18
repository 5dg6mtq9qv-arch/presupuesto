import calendar
import logging
from datetime import datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from html import escape

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone

logger = logging.getLogger(__name__)

from .models import (
    Acreedor,
    Categoria,
    CuentaFinanciera,
    Deuda,
    MetodoPago,
    MovimientoFinanciero,
    MovimientoRecurrente,
    Notificacion,
    PagoDeuda,
    PerfilUsuario,
    PresupuestoMensual,
    RecomendacionFinanciera,
    Tarea,
    TransferenciaCuenta,
)


def detalle_saldo_cuenta(cuenta):
    """Calcula el saldo de una cuenta desde una unica fuente de verdad."""
    saldo_inicial = Decimal(cuenta.saldo_inicial)
    movimientos = MovimientoFinanciero.objects.filter(
        usuario=cuenta.usuario,
        cuenta=cuenta,
        estado=MovimientoFinanciero.Estado.CONFIRMADO,
    )
    ingresos = movimientos.filter(
        tipo=MovimientoFinanciero.Tipo.INGRESO,
    ).aggregate(total=Sum("monto"))["total"] or Decimal("0")
    gastos = movimientos.filter(
        tipo=MovimientoFinanciero.Tipo.GASTO,
    ).exclude(
        metodo_pago__tipo=MetodoPago.Tipo.CREDITO,
    ).aggregate(total=Sum("monto"))["total"] or Decimal("0")
    pagos_deuda = PagoDeuda.objects.filter(
        deuda__usuario=cuenta.usuario,
        cuenta=cuenta,
        estado=PagoDeuda.Estado.CONFIRMADO,
    ).aggregate(total=Sum("monto"))["total"] or Decimal("0")
    transferencias_entrantes = TransferenciaCuenta.objects.filter(
        usuario=cuenta.usuario,
        cuenta_destino=cuenta,
    ).aggregate(total=Sum("monto"))["total"] or Decimal("0")
    transferencias_salientes = TransferenciaCuenta.objects.filter(
        usuario=cuenta.usuario,
        cuenta_origen=cuenta,
    ).aggregate(total=Sum("monto"))["total"] or Decimal("0")
    saldo_actual = (
        saldo_inicial
        + ingresos
        - gastos
        - pagos_deuda
        + transferencias_entrantes
        - transferencias_salientes
    )
    return {
        "saldo_inicial": saldo_inicial,
        "ingresos_confirmados": ingresos,
        "gastos_confirmados": gastos,
        "pagos_deuda_confirmados": pagos_deuda,
        "transferencias_entrantes": transferencias_entrantes,
        "transferencias_salientes": transferencias_salientes,
        "saldo_actual": saldo_actual,
    }


def saldo_actual_cuenta(cuenta):
    return detalle_saldo_cuenta(cuenta)["saldo_actual"]


def generar_notificaciones_usuario(user, *, hoy=None):
    """Materializa alertas accionables sin duplicarlas entre ejecuciones."""
    hoy = hoy or timezone.localdate()
    # Organización es un dominio separado; solo aporta sus avisos al buzón común.
    if user.is_superuser or user.has_perm("organizacion.access_organization"):
        from organizacion.services import generar_notificaciones_organizacion
        generar_notificaciones_organizacion(user, hoy)
    limite = hoy + timedelta(days=7)
    activas = set()

    pagos = PagoDeuda.objects.filter(
        deuda__usuario=user,
        estado=PagoDeuda.Estado.PENDIENTE,
        fecha__lte=limite,
    ).select_related("deuda")
    for pago in pagos:
        clave = f"pago:{pago.pk}:{pago.fecha.isoformat()}"
        activas.add(clave)
        vencida = pago.fecha < hoy
        Notificacion.objects.update_or_create(
            usuario=user,
            clave=clave,
            defaults={
                "tipo": Notificacion.Tipo.VENCIMIENTO,
                "titulo": "Cuota vencida" if vencida else "Cuota próxima",
                "mensaje": (
                    f"{pago.deuda.acreedor} · {pago.deuda.concepto}: "
                    f"{pago.monto:.2f} para el {pago.fecha:%d/%m/%Y}."
                ),
                "url": "/deudas/",
            },
        )

    movimientos_mes = MovimientoFinanciero.objects.filter(
        usuario=user,
        tipo=MovimientoFinanciero.Tipo.GASTO,
        estado=MovimientoFinanciero.Estado.CONFIRMADO,
        fecha__year=hoy.year,
        fecha__month=hoy.month,
    )
    presupuestos = PresupuestoMensual.objects.filter(
        usuario=user,
        anio=hoy.year,
        mes=hoy.month,
    ).select_related("categoria")
    for presupuesto in presupuestos:
        categoria_ids = [presupuesto.categoria_id]
        if not presupuesto.categoria.parent_id:
            categoria_ids.extend(presupuesto.categoria.subcategorias.values_list("pk", flat=True))
        usado = movimientos_mes.filter(categoria_id__in=categoria_ids).aggregate(
            total=Sum("monto")
        )["total"] or Decimal("0")
        if presupuesto.monto <= 0 or usado < presupuesto.monto * Decimal("0.80"):
            continue
        tramo = "100" if usado >= presupuesto.monto else "80"
        clave = f"presupuesto:{presupuesto.pk}:{hoy.year}-{hoy.month}:{tramo}"
        activas.add(clave)
        porcentaje = (usado / presupuesto.monto * Decimal("100")).quantize(Decimal("0.1"))
        Notificacion.objects.update_or_create(
            usuario=user,
            clave=clave,
            defaults={
                "tipo": Notificacion.Tipo.PRESUPUESTO,
                "titulo": "Presupuesto excedido" if tramo == "100" else "Presupuesto al 80%",
                "mensaje": f"{presupuesto.categoria.nombre}: has usado {porcentaje}% ({usado:.2f} de {presupuesto.monto:.2f}).",
                "url": "/presupuestos/",
            },
        )

    recomendacion = RecomendacionFinanciera.objects.filter(
        usuario=user,
        estado=RecomendacionFinanciera.Estado.NUEVA,
    ).order_by("-prioridad", "-creado").first()
    if recomendacion:
        clave = f"recomendacion:{recomendacion.pk}"
        activas.add(clave)
        Notificacion.objects.update_or_create(
            usuario=user,
            clave=clave,
            defaults={
                "tipo": Notificacion.Tipo.RECOMENDACION,
                "titulo": recomendacion.titulo,
                "mensaje": recomendacion.resumen[:300],
                "url": "/asistente/",
            },
        )

    tareas_pendientes = Tarea.objects.filter(
        usuario=user,
        estado__in=[Tarea.Estado.PENDIENTE, Tarea.Estado.EN_PROGRESO],
        fecha__lte=hoy,
    ).order_by("fecha", "hora_programada", "titulo")[:10]
    for tarea in tareas_pendientes:
        clave = f"tarea:{tarea.pk}:{tarea.fecha.isoformat()}"
        activas.add(clave)
        atrasada = tarea.fecha < hoy
        hora_txt = f" a las {tarea.hora_programada:%H:%M}" if tarea.hora_programada else ""
        Notificacion.objects.update_or_create(
            usuario=user,
            clave=clave,
            defaults={
                "tipo": Notificacion.Tipo.TAREA,
                "titulo": "Tarea atrasada" if atrasada else "Tarea para hoy",
                "mensaje": f"{tarea.titulo} ({tarea.fecha:%d/%m/%Y}{hora_txt}).",
                "url": "/tareas/",
            },
        )

    # Las alertas automáticas que dejaron de aplicar no deben seguir pendientes.
    prefijos = ("pago:", "presupuesto:", "recomendacion:", "tarea:")
    obsoletas = Notificacion.objects.filter(usuario=user, leida=False).filter(
        Q(clave__startswith=prefijos[0])
        | Q(clave__startswith=prefijos[1])
        | Q(clave__startswith=prefijos[2])
        | Q(clave__startswith=prefijos[3])
    )
    if activas:
        obsoletas.exclude(clave__in=activas).update(leida=True, leida_en=timezone.now())
    else:
        obsoletas.update(leida=True, leida_en=timezone.now())
    return Notificacion.objects.filter(usuario=user, leida=False).count()


@transaction.atomic
def sincronizar_deuda_compra_credito(movimiento):
    """Create or keep in sync the payable generated by a credit-card purchase."""
    es_compra_credito = (
        movimiento.estado == MovimientoFinanciero.Estado.CONFIRMADO
        and movimiento.tipo == MovimientoFinanciero.Tipo.GASTO
        and movimiento.metodo_pago_id
        and movimiento.metodo_pago.tipo == MetodoPago.Tipo.CREDITO
        and movimiento.fecha_pago
        and movimiento.acreedor_credito_id
    )
    deuda = Deuda.objects.select_for_update().filter(movimiento_origen=movimiento).first()

    if not es_compra_credito:
        if deuda:
            if deuda.pagos.filter(estado=PagoDeuda.Estado.CONFIRMADO).exists():
                deuda.estado = Deuda.Estado.CANCELADA
                deuda.save(update_fields=["estado"])
            else:
                deuda.delete()
        return None

    acreedor = movimiento.acreedor_credito
    numero_cuotas = max(1, movimiento.numero_cuotas_credito)
    monto_movimiento = Decimal(movimiento.monto)
    fecha_ultima_cuota = sumar_meses(movimiento.fecha_pago, numero_cuotas - 1)
    if deuda is None:
        deuda = Deuda.objects.create(
            usuario=movimiento.usuario,
            movimiento_origen=movimiento,
            categoria=movimiento.categoria,
            acreedor=acreedor.nombre,
            acreedor_entidad=acreedor,
            concepto=movimiento.concepto,
            monto_inicial=movimiento.monto,
            saldo_actual=movimiento.monto,
            numero_cuotas=numero_cuotas,
            fecha_inicio=movimiento.fecha,
            fecha_primera_cuota=movimiento.fecha_pago,
            fecha_vencimiento=fecha_ultima_cuota,
            nota="Generada automáticamente desde una compra con tarjeta de crédito.",
        )
    elif not deuda.pagos.filter(estado=PagoDeuda.Estado.CONFIRMADO).exists():
        deuda.categoria = movimiento.categoria
        deuda.acreedor = acreedor.nombre
        deuda.acreedor_entidad = acreedor
        deuda.concepto = movimiento.concepto
        deuda.monto_inicial = movimiento.monto
        deuda.saldo_actual = movimiento.monto
        deuda.fecha_inicio = movimiento.fecha
        deuda.fecha_primera_cuota = movimiento.fecha_pago
        deuda.numero_cuotas = numero_cuotas
        deuda.fecha_vencimiento = fecha_ultima_cuota
        deuda.estado = Deuda.Estado.ACTIVA
        deuda.save()

    if not deuda.pagos.filter(estado=PagoDeuda.Estado.CONFIRMADO).exists():
        deuda.pagos.all().delete()
        monto_base = (monto_movimiento / Decimal(numero_cuotas)).quantize(
            Decimal("0.01"),
            rounding=ROUND_HALF_UP,
        )
        acumulado = Decimal("0")
        for cuota_numero in range(1, numero_cuotas + 1):
            monto_cuota = monto_base
            if cuota_numero == numero_cuotas:
                monto_cuota = monto_movimiento - acumulado
            PagoDeuda.objects.create(
                deuda=deuda,
                cuota_numero=cuota_numero,
                monto=monto_cuota,
                fecha=sumar_meses(movimiento.fecha_pago, cuota_numero - 1),
                estado=PagoDeuda.Estado.PENDIENTE,
                nota="Cuota de tarjeta generada desde el gasto a crédito.",
            )
            acumulado += monto_cuota
    return deuda


DEFAULT_FINANCIAL_CATEGORIES = [
    ("Comida", "#ef4444", ["Almuerzo", "Merienda", "Cena", "Restaurante", "Supermercado", "Café"]),
    ("Compras", "#38bdf8", ["Ropa", "Tecnología", "Hogar", "Regalos"]),
    ("Vivienda", "#f59e0b", ["Arriendo", "Servicios básicos", "Mantenimiento"]),
    ("Transporte", "#64748b", ["Bus", "Taxi", "Combustible", "Peaje"]),
    ("Vehículo", "#a855f7", ["Mantenimiento", "Parqueadero", "Seguro"]),
    ("Vida y entretenimiento", "#22c55e", ["Salud", "Deporte", "Ocio", "Suscripciones"]),
    ("Comunicación, PC", "#6366f1", ["Internet", "Celular", "Software", "Equipos"]),
    ("Ingresos", "#10b981", ["Salario", "Venta", "Freelance", "Intereses"]),
]


def generar_recomendaciones_financieras(
    *,
    ingresos,
    gastos,
    pagos_deuda,
    cuotas_proximas,
    saldo_deudas,
    gastos_categoria,
    gastos_recurrentes,
    movimientos_count,
    sin_categoria_count,
    presupuestos=None,
    deuda_prioritaria=None,
):
    """Return deterministic, explainable advice from registered financial data."""
    dinero = Decimal("0.01")
    ingresos = Decimal(ingresos)
    gastos = Decimal(gastos)
    pagos_deuda = Decimal(pagos_deuda)
    cuotas_proximas = Decimal(cuotas_proximas)
    saldo_deudas = Decimal(saldo_deudas)
    resultado = ingresos - gastos - pagos_deuda
    recomendaciones = []

    def agregar(prioridad, tipo, titulo, detalle, impacto=None, accion=""):
        recomendaciones.append(
            {
                "prioridad": prioridad,
                "tipo": tipo,
                "titulo": titulo,
                "detalle": detalle,
                "impacto": Decimal(impacto).quantize(dinero, rounding=ROUND_HALF_UP) if impacto is not None else None,
                "accion": accion,
            }
        )

    if movimientos_count == 0:
        agregar(
            10,
            "datos",
            "Registra movimientos para recibir recomendaciones",
            "No hay movimientos confirmados en el periodo. Sin una base real no es responsable sugerir recortes o metas.",
            accion="Registra ingresos y gastos con su fecha y categoría.",
        )
        return recomendaciones

    if not ingresos:
        agregar(
            10,
            "alerta",
            "Falta registrar ingresos",
            f"Hay {gastos:.2f} en gastos y {pagos_deuda:.2f} en pagos de deuda, pero ningún ingreso confirmado.",
            impacto=gastos + pagos_deuda,
            accion="Registra tus ingresos o define una fuente que cubra al menos ese importe.",
        )
    elif resultado < 0:
        faltante = abs(resultado)
        agregar(
            10,
            "alerta",
            "Cierra el déficit del periodo",
            f"Los gastos y pagos de deuda superan los ingresos en {faltante:.2f}.",
            impacto=faltante,
            accion=f"Reduce costos o aumenta ingresos en al menos {faltante:.2f} para llegar a equilibrio.",
        )
    else:
        meta_ahorro = (ingresos * Decimal("0.10")).quantize(dinero, rounding=ROUND_HALF_UP)
        if resultado >= meta_ahorro and meta_ahorro > 0:
            agregar(
                4,
                "oportunidad",
                "Aparta un ahorro automático",
                f"El resultado disponible de {resultado:.2f} permite separar el 10% de los ingresos sin quedar en déficit.",
                impacto=meta_ahorro,
                accion=f"Programa un ahorro de {meta_ahorro:.2f} después de recibir tus ingresos.",
            )
        elif meta_ahorro > resultado:
            brecha = meta_ahorro - resultado
            agregar(
                6,
                "mejora",
                "Construye margen para ahorrar",
                f"Para ahorrar el 10% de tus ingresos faltan {brecha:.2f} de margen en este periodo.",
                impacto=brecha,
                accion="Busca esa mejora entre gastos variables o ingresos adicionales.",
            )

    if ingresos:
        carga_actual = (gastos + pagos_deuda) / ingresos
        if carga_actual >= Decimal("0.80"):
            objetivo_costos = ingresos * Decimal("0.70")
            reduccion = max(Decimal("0"), gastos + pagos_deuda - objetivo_costos)
            agregar(
                9,
                "alerta" if carga_actual >= 1 else "mejora",
                "Reduce la presión sobre tus ingresos",
                f"Gastos y deuda consumen {carga_actual * Decimal('100'):.1f}% de los ingresos confirmados.",
                impacto=reduccion,
                accion=f"Un objetivo inicial es liberar {reduccion:.2f} para bajar la carga hacia el 70%.",
            )

        carga_proxima = cuotas_proximas / ingresos
        if cuotas_proximas and carga_proxima >= Decimal("0.30"):
            agregar(
                8,
                "deuda",
                "Prepara las próximas cuotas",
                f"Las cuotas registradas próximas equivalen al {carga_proxima * Decimal('100'):.1f}% de los ingresos del periodo.",
                impacto=cuotas_proximas,
                accion="Reserva primero las cuotas y evita añadir nuevas obligaciones hasta recuperar margen.",
            )

    if deuda_prioritaria and deuda_prioritaria.get("tasa_interes_anual"):
        tasa = Decimal(deuda_prioritaria["tasa_interes_anual"])
        minimo = deuda_prioritaria.get("pago_minimo")
        detalle_minimo = f" Su pago mínimo registrado es {Decimal(minimo):.2f}." if minimo is not None else ""
        agregar(
            9,
            "deuda",
            f"Prioriza {deuda_prioritaria['concepto']}",
            f"Es la deuda activa con mayor interés registrado ({tasa:.2f}% anual).{detalle_minimo}",
            impacto=deuda_prioritaria["saldo_actual"],
            accion="Cubre todas las cuotas mínimas y dirige cualquier abono adicional a esta deuda de mayor costo.",
        )

    if gastos_categoria and gastos > 0:
        principal = gastos_categoria[0]
        total_principal = Decimal(str(principal["total"]))
        concentracion = total_principal / gastos
        if concentracion >= Decimal("0.25"):
            ahorro_posible = total_principal * Decimal("0.10")
            agregar(
                7,
                "gasto",
                f"Revisa la categoría {principal['categoria']}",
                f"Concentra {concentracion * Decimal('100'):.1f}% del gasto ({total_principal:.2f}).",
                impacto=ahorro_posible,
                accion=f"Revisa sus movimientos: una mejora del 10% liberaría cerca de {ahorro_posible:.2f}.",
            )

    recurrentes = list(gastos_recurrentes)
    if recurrentes:
        total_recurrente = sum((Decimal(item.monto) for item in recurrentes), Decimal("0"))
        mayor = max(recurrentes, key=lambda item: item.monto)
        agregar(
            5,
            "recurrente",
            "Audita tus costos recurrentes",
            f"Hay {len(recurrentes)} costos activos por {total_recurrente:.2f} al mes; el mayor es {mayor.concepto} ({mayor.monto:.2f}).",
            impacto=total_recurrente * Decimal("0.10"),
            accion="Confirma que cada suscripción o servicio siga siendo necesario y renegocia el de mayor valor.",
        )

    excesos = [item for item in (presupuestos or []) if item["usado"] > item["presupuesto"]]
    if excesos:
        exceso_total = sum((item["usado"] - item["presupuesto"] for item in excesos), Decimal("0"))
        nombres = ", ".join(item["categoria"] for item in excesos[:3])
        agregar(
            8,
            "presupuesto",
            "Corrige categorías sobre presupuesto",
            f"{nombres} superan el límite definido por un total de {exceso_total:.2f}.",
            impacto=exceso_total,
            accion="Detén gastos no esenciales en esas categorías o ajusta el presupuesto si el límite ya no es realista.",
        )

    if sin_categoria_count:
        agregar(
            3,
            "datos",
            "Clasifica movimientos pendientes",
            f"Hay {sin_categoria_count} movimientos sin categoría; esto reduce la precisión del análisis por tipo de gasto.",
            accion="Asigna una categoría antes de tomar decisiones de recorte.",
        )

    if saldo_deudas and not any(item["tipo"] == "deuda" for item in recomendaciones):
        agregar(
            2,
            "deuda",
            "Mantén visible la deuda activa",
            f"El saldo pendiente registrado es {saldo_deudas:.2f}.",
            accion="Verifica fechas y montos de las cuotas para que la proyección permanezca actualizada.",
        )

    recomendaciones.sort(key=lambda item: item["prioridad"], reverse=True)
    return recomendaciones[:6]


@transaction.atomic
def ensure_user_finance_setup(user):
    """Provision the minimum useful workspace for every new or existing user."""
    for name, category_type, color in [
        ("General", CuentaFinanciera.Tipo.OTRO, "#64748b"),
        ("Efectivo", CuentaFinanciera.Tipo.EFECTIVO, "#22c55e"),
    ]:
        CuentaFinanciera.objects.get_or_create(
            usuario=user,
            nombre=name,
            defaults={"tipo": category_type, "color": color},
        )

    for name, payment_type in [
        ("Efectivo", MetodoPago.Tipo.EFECTIVO),
        ("Transferencia", MetodoPago.Tipo.TRANSFERENCIA),
        ("Débito", MetodoPago.Tipo.DEBITO),
        ("Crédito", MetodoPago.Tipo.CREDITO),
    ]:
        MetodoPago.objects.get_or_create(
            usuario=user,
            nombre=name,
            defaults={"tipo": payment_type},
        )

    for name, color, children in DEFAULT_FINANCIAL_CATEGORIES:
        parent, _ = Categoria.objects.get_or_create(
            usuario=user,
            tipo=Categoria.Tipo.FINANZAS,
            parent=None,
            nombre=name,
            defaults={"color": color},
        )
        for child_name in ["General", *children]:
            Categoria.objects.get_or_create(
                usuario=user,
                tipo=Categoria.Tipo.FINANZAS,
                parent=parent,
                nombre=child_name,
                defaults={"color": parent.color or color},
            )


def fecha_recurrente_para_mes(anio, mes, dia_mes):
    ultimo_dia = calendar.monthrange(anio, mes)[1]
    return datetime(anio, mes, min(dia_mes, ultimo_dia)).date()


def siguiente_mes(anio, mes):
    if mes == 12:
        return anio + 1, 1
    return anio, mes + 1


def sumar_meses(fecha, meses):
    month_index = fecha.month - 1 + int(meses)
    anio = fecha.year + month_index // 12
    mes = month_index % 12 + 1
    dia = min(fecha.day, calendar.monthrange(anio, mes)[1])
    return fecha.replace(year=anio, month=mes, day=dia)


def fecha_cuota_deuda(deuda, cuota_numero):
    primera_cuota = deuda.fecha_primera_cuota or sumar_meses(deuda.fecha_inicio, 1)
    primera_cuota_numero = deuda.cuotas_pagadas_previas + 1
    return sumar_meses(primera_cuota, cuota_numero - primera_cuota_numero)


@transaction.atomic
def crear_historial_inicial_deuda(deuda, hasta_fecha=None):
    """Reconstruct confirmed installments from the opening and current balances.

    This is only used when a debt is first loaded into the system. It never
    changes ``saldo_actual`` because that balance already includes these
    historical payments.
    """
    hasta_fecha = hasta_fecha or timezone.localdate()
    deuda = Deuda.objects.select_for_update().get(pk=deuda.pk)
    if deuda.pagos.exists() or deuda.numero_cuotas < 1 or deuda.monto_inicial <= 0:
        return []

    total_pagado = max(Decimal("0"), deuda.monto_inicial - deuda.saldo_actual)
    if total_pagado <= 0:
        return []

    cuota_teorica = deuda.monto_inicial / Decimal(deuda.numero_cuotas)
    cuotas_por_saldo = int(
        (total_pagado / cuota_teorica).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )
    cuotas_vencidas = sum(
        fecha_cuota_deuda(deuda, numero) <= hasta_fecha
        for numero in range(1, deuda.numero_cuotas + 1)
    )
    cuotas_pagadas = min(deuda.numero_cuotas, cuotas_vencidas, cuotas_por_saldo)
    if cuotas_pagadas <= 0:
        return []

    monto_base = (total_pagado / Decimal(cuotas_pagadas)).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP,
    )
    creados = []
    acumulado = Decimal("0")
    for numero in range(1, cuotas_pagadas + 1):
        monto = monto_base
        if numero == cuotas_pagadas:
            monto = total_pagado - acumulado
        pago = PagoDeuda.objects.create(
            deuda=deuda,
            monto=monto,
            fecha=fecha_cuota_deuda(deuda, numero),
            cuota_numero=numero,
            estado=PagoDeuda.Estado.CONFIRMADO,
            confirmado_en=timezone.now(),
            nota="Cuota historica reconstruida al registrar el saldo actual.",
        )
        creados.append(pago)
        acumulado += monto
    return creados


@transaction.atomic
def reprogramar_fechas_cuotas(deuda):
    """Align every numbered payment with the debt's current start date."""
    deuda = Deuda.objects.select_for_update().get(pk=deuda.pk)
    actualizados = []
    for pago in deuda.pagos.filter(cuota_numero__isnull=False):
        nueva_fecha = fecha_cuota_deuda(deuda, pago.cuota_numero)
        if pago.fecha == nueva_fecha:
            continue
        pago.fecha = nueva_fecha
        pago.save(update_fields=["fecha"])
        actualizados.append(pago)
    return actualizados


@transaction.atomic
def sincronizar_cuotas_pendientes_deuda(deuda):
    """Build the complete outstanding installment plan for a debt."""
    deuda = Deuda.objects.select_for_update().get(pk=deuda.pk)
    deuda.pagos.filter(
        estado=PagoDeuda.Estado.PENDIENTE,
        cuota_numero__isnull=False,
    ).delete()

    if deuda.estado != Deuda.Estado.ACTIVA or deuda.saldo_actual <= 0:
        return []

    cuotas_confirmadas = set(
        deuda.pagos.filter(
            estado=PagoDeuda.Estado.CONFIRMADO,
            cuota_numero__isnull=False,
        ).values_list("cuota_numero", flat=True)
    )
    numeros_pendientes = [
        numero
        for numero in range(deuda.cuotas_pagadas_previas + 1, deuda.numero_cuotas + 1)
        if numero not in cuotas_confirmadas
    ]
    if not numeros_pendientes:
        return []

    monto_base = (deuda.saldo_actual / Decimal(len(numeros_pendientes))).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP,
    )
    creados = []
    acumulado = Decimal("0")
    for posicion, numero in enumerate(numeros_pendientes, start=1):
        monto = monto_base
        if posicion == len(numeros_pendientes):
            monto = deuda.saldo_actual - acumulado
        pago = PagoDeuda.objects.create(
            deuda=deuda,
            monto=monto,
            fecha=fecha_cuota_deuda(deuda, numero),
            cuota_numero=numero,
            estado=PagoDeuda.Estado.PENDIENTE,
            nota="Cuota programada según el plan de la deuda.",
        )
        creados.append(pago)
        acumulado += monto
    return creados


def iter_fechas_recurrentes_vencidas(recurrente, hasta_fecha):
    creado_local = timezone.localtime(recurrente.creado)
    anio = creado_local.year
    mes = creado_local.month

    while True:
        fecha = fecha_recurrente_para_mes(anio, mes, recurrente.dia_mes)
        if fecha > hasta_fecha:
            break

        vence_en = timezone.make_aware(
            datetime.combine(fecha, time.min),
            timezone.get_current_timezone(),
        )
        if vence_en > creado_local:
            yield fecha

        anio, mes = siguiente_mes(anio, mes)


def movimientos_recurrentes_programados(usuario, fecha_inicio, fecha_fin, tipo=None, categoria_id=None):
    recurrentes = MovimientoRecurrente.objects.filter(
        usuario=usuario,
        activo=True,
    ).select_related("categoria__parent", "cuenta", "metodo_pago")
    if tipo in {MovimientoFinanciero.Tipo.INGRESO, MovimientoFinanciero.Tipo.GASTO}:
        recurrentes = recurrentes.filter(tipo=tipo)
    if categoria_id:
        if isinstance(categoria_id, (list, tuple, set)):
            recurrentes = recurrentes.filter(categoria_id__in=categoria_id)
        else:
            recurrentes = recurrentes.filter(categoria_id=categoria_id)

    programados = []
    for recurrente in recurrentes:
        meses_confirmados = set(
            MovimientoFinanciero.objects.filter(
                usuario=usuario,
                estado=MovimientoFinanciero.Estado.CONFIRMADO,
                recurrente=recurrente,
                fecha__lte=fecha_fin,
            ).values_list("fecha__year", "fecha__month")
        )
        for fecha in iter_fechas_recurrentes_vencidas(recurrente, fecha_fin):
            if fecha < fecha_inicio or (fecha.year, fecha.month) in meses_confirmados:
                continue
            programados.append(
                {
                    "recurrente": recurrente,
                    "tipo": recurrente.tipo,
                    "categoria": recurrente.categoria,
                    "monto": recurrente.monto,
                    "fecha": fecha,
                }
            )

    return programados


def generar_movimientos_recurrentes(hasta_fecha=None, usuario=None, *, solo_automaticos=False):
    hasta_fecha = hasta_fecha or timezone.localdate()
    recurrentes = MovimientoRecurrente.objects.filter(activo=True).select_related(
        "usuario",
        "categoria",
        "cuenta",
        "metodo_pago",
        "acreedor_credito",
    )
    if usuario is not None:
        recurrentes = recurrentes.filter(usuario=usuario)
    if solo_automaticos:
        recurrentes = recurrentes.filter(aplicar_automaticamente=True)

    creados = []
    omitidos = 0

    for recurrente in recurrentes:
        for fecha in iter_fechas_recurrentes_vencidas(recurrente, hasta_fecha):
            if MovimientoFinanciero.objects.filter(
                usuario=recurrente.usuario,
                recurrente=recurrente,
                fecha__year=fecha.year,
                fecha__month=fecha.month,
            ).exists():
                omitidos += 1
                continue
            es_credito, fecha_pago = datos_credito_recurrente(recurrente, fecha)
            movimiento = MovimientoFinanciero(
                usuario=recurrente.usuario,
                tipo=recurrente.tipo,
                categoria=recurrente.categoria,
                cuenta=None if es_credito else recurrente.cuenta,
                metodo_pago=recurrente.metodo_pago,
                acreedor_credito=recurrente.acreedor_credito if es_credito else None,
                fecha_pago=fecha_pago,
                numero_cuotas_credito=1,
                recurrente=recurrente,
                concepto=recurrente.concepto,
                monto=recurrente.monto,
                fecha=fecha,
                nota=recurrente.nota,
                estado=(
                    MovimientoFinanciero.Estado.CONFIRMADO
                    if recurrente.aplicar_automaticamente and (recurrente.cuenta_id or es_credito)
                    else MovimientoFinanciero.Estado.PENDIENTE
                ),
            )
            try:
                with transaction.atomic():
                    movimiento.save()
                    if es_credito and movimiento.estado == MovimientoFinanciero.Estado.CONFIRMADO:
                        sincronizar_deuda_compra_credito(movimiento)
            except IntegrityError:
                omitidos += 1
                continue
            creados.append(movimiento)

    return creados, omitidos


def datos_credito_recurrente(recurrente, fecha):
    es_credito = bool(
        recurrente.tipo == MovimientoFinanciero.Tipo.GASTO
        and recurrente.metodo_pago_id
        and recurrente.metodo_pago.tipo == MetodoPago.Tipo.CREDITO
        and recurrente.acreedor_credito_id
        and recurrente.dia_pago_credito
    )
    if not es_credito:
        return False, None
    anio_pago, mes_pago = (siguiente_mes(fecha.year, fecha.month)
                           if recurrente.pago_mes_siguiente else (fecha.year, fecha.month))
    fecha_pago = fecha_recurrente_para_mes(
        anio_pago, mes_pago, recurrente.dia_pago_credito,
    )
    if fecha_pago < fecha:
        anio_pago, mes_pago = siguiente_mes(fecha.year, fecha.month)
        fecha_pago = fecha_recurrente_para_mes(
            anio_pago, mes_pago, recurrente.dia_pago_credito,
        )
    return True, fecha_pago


@transaction.atomic
def sincronizar_movimientos_recurrentes_pendientes(recurrente):
    """Refresh generated movements that have not consumed money or debt payments."""
    actualizados = 0
    movimientos = MovimientoFinanciero.objects.select_for_update().filter(
        recurrente=recurrente,
        usuario=recurrente.usuario,
    )
    for movimiento in movimientos:
        era_credito_confirmado = (
            movimiento.estado == MovimientoFinanciero.Estado.CONFIRMADO
            and movimiento.metodo_pago_id
            and movimiento.metodo_pago.tipo == MetodoPago.Tipo.CREDITO
        )
        if movimiento.estado != MovimientoFinanciero.Estado.PENDIENTE and not era_credito_confirmado:
            continue
        if era_credito_confirmado and PagoDeuda.objects.filter(
            deuda__movimiento_origen=movimiento,
            estado=PagoDeuda.Estado.CONFIRMADO,
        ).exists():
            continue
        fecha = fecha_recurrente_para_mes(
            movimiento.fecha.year, movimiento.fecha.month, recurrente.dia_mes,
        )
        es_credito, fecha_pago = datos_credito_recurrente(recurrente, fecha)
        movimiento.tipo = recurrente.tipo
        movimiento.categoria = recurrente.categoria
        movimiento.cuenta = None if es_credito else recurrente.cuenta
        movimiento.metodo_pago = recurrente.metodo_pago
        movimiento.acreedor_credito = recurrente.acreedor_credito if es_credito else None
        movimiento.fecha_pago = fecha_pago
        movimiento.numero_cuotas_credito = 1
        movimiento.concepto = recurrente.concepto
        movimiento.monto = recurrente.monto
        movimiento.fecha = fecha
        movimiento.nota = recurrente.nota
        if era_credito_confirmado and not es_credito:
            movimiento.estado = MovimientoFinanciero.Estado.PENDIENTE
        movimiento.save()
        sincronizar_deuda_compra_credito(movimiento)
        actualizados += 1
    return actualizados


def iter_cuotas_deuda_vencidas(deuda, hasta_fecha):
    creado_local = timezone.localtime(deuda.creado)
    cuotas_registradas = set(
        deuda.pagos.filter(cuota_numero__isnull=False).values_list("cuota_numero", flat=True)
    )
    pagos_manuales = deuda.pagos.filter(cuota_numero__isnull=True).count()

    primera_cuota_pendiente = max(deuda.cuotas_pagadas_previas + 1, pagos_manuales + 1)
    for cuota_numero in range(primera_cuota_pendiente, deuda.numero_cuotas + 1):
        if cuota_numero in cuotas_registradas:
            continue
        fecha = fecha_cuota_deuda(deuda, cuota_numero)
        if fecha > hasta_fecha:
            break

        vence_en = timezone.make_aware(
            datetime.combine(fecha, time.min),
            timezone.get_current_timezone(),
        )
        if vence_en > creado_local:
            yield cuota_numero, fecha


def generar_pagos_deudas(hasta_fecha=None, usuario=None):
    hasta_fecha = hasta_fecha or timezone.localdate()
    deudas = Deuda.objects.filter(
        estado=Deuda.Estado.ACTIVA,
        saldo_actual__gt=0,
    ).prefetch_related("pagos")
    if usuario is not None:
        deudas = deudas.filter(usuario=usuario)

    creados = []
    omitidos = 0

    for deuda in deudas:
        for cuota_numero, fecha in iter_cuotas_deuda_vencidas(deuda, hasta_fecha):
            try:
                with transaction.atomic():
                    deuda_actual = Deuda.objects.select_for_update().get(pk=deuda.pk)
                    if deuda_actual.estado != Deuda.Estado.ACTIVA or deuda_actual.saldo_actual <= 0:
                        break
                    if PagoDeuda.objects.filter(deuda=deuda_actual, cuota_numero=cuota_numero).exists():
                        omitidos += 1
                        continue

                    pendiente_programado = deuda_actual.pagos.filter(
                        estado=PagoDeuda.Estado.PENDIENTE,
                    ).aggregate(total=Sum("monto"))["total"] or Decimal("0")
                    saldo_por_programar = max(Decimal("0"), deuda_actual.saldo_actual - pendiente_programado)
                    cuotas_registradas = deuda_actual.pagos.count()
                    cuotas_restantes = max(1, deuda_actual.numero_cuotas - cuotas_registradas)
                    monto = (saldo_por_programar / Decimal(cuotas_restantes)).quantize(
                        Decimal("0.01"),
                        rounding=ROUND_HALF_UP,
                    )
                    monto = min(monto, saldo_por_programar)
                    if monto <= 0:
                        break
                    pago = PagoDeuda.objects.create(
                        deuda=deuda_actual,
                        monto=monto,
                        fecha=fecha,
                        cuota_numero=cuota_numero,
                        estado=PagoDeuda.Estado.PENDIENTE,
                        nota="Cuota programada automáticamente; pendiente de confirmación.",
                    )
            except IntegrityError:
                omitidos += 1
                continue
            creados.append(pago)

    return creados, omitidos


def generar_finanzas_automaticas(hasta_fecha=None, usuario=None):
    movimientos, movimientos_omitidos = generar_movimientos_recurrentes(
        hasta_fecha=hasta_fecha,
        usuario=usuario,
    )
    pagos, pagos_omitidos = generar_pagos_deudas(
        hasta_fecha=hasta_fecha,
        usuario=usuario,
    )
    return {
        "movimientos": movimientos,
        "movimientos_omitidos": movimientos_omitidos,
        "pagos_deuda": pagos,
        "pagos_deuda_omitidos": pagos_omitidos,
    }


def cuotas_deudas_programadas(
    usuario,
    fecha_inicio,
    fecha_fin,
    categoria_id=None,
    etiqueta_ids=None,
):
    deudas = Deuda.objects.filter(
        usuario=usuario,
        estado=Deuda.Estado.ACTIVA,
        saldo_actual__gt=0,
    ).prefetch_related("pagos")
    if categoria_id:
        if isinstance(categoria_id, (list, tuple, set)):
            deudas = deudas.filter(categoria_id__in=categoria_id)
        else:
            deudas = deudas.filter(categoria_id=categoria_id)
    if etiqueta_ids:
        deudas = deudas.filter(etiquetas__id__in=etiqueta_ids).distinct()

    cuotas = []
    total = Decimal("0")

    for deuda in deudas:
        creado_local = timezone.localtime(deuda.creado)
        pagos = list(deuda.pagos.all())
        pagos_count = len(pagos)
        cuotas_registradas = {
            pago.cuota_numero for pago in pagos if pago.cuota_numero is not None
        }
        pagos_manuales = sum(pago.cuota_numero is None for pago in pagos)
        pendiente_programado = sum(
            (pago.monto for pago in pagos if pago.estado == PagoDeuda.Estado.PENDIENTE),
            Decimal("0"),
        )
        saldo_virtual = max(Decimal("0"), deuda.saldo_actual - pendiente_programado)

        for pago in pagos:
            if pago.cuota_numero and fecha_inicio <= pago.fecha <= fecha_fin:
                cuotas.append(
                    {
                        "deuda": deuda,
                        "cuota_numero": pago.cuota_numero,
                        "fecha": pago.fecha,
                        "monto": pago.monto,
                        "estado": pago.estado,
                    }
                )
                total += pago.monto

        for cuota_numero in range(pagos_manuales + 1, deuda.numero_cuotas + 1):
            if cuota_numero in cuotas_registradas:
                continue
            fecha = fecha_cuota_deuda(deuda, cuota_numero)
            vence_en = timezone.make_aware(
                datetime.combine(fecha, time.min),
                timezone.get_current_timezone(),
            )
            if vence_en <= creado_local:
                continue
            if fecha > fecha_fin:
                break

            cuotas_restantes = max(1, deuda.numero_cuotas - cuota_numero + 1)
            monto = (saldo_virtual / Decimal(cuotas_restantes)).quantize(
                Decimal("0.01"),
                rounding=ROUND_HALF_UP,
            )
            monto = min(monto, saldo_virtual)

            if fecha_inicio <= fecha <= fecha_fin:
                cuotas.append(
                    {
                        "deuda": deuda,
                        "cuota_numero": cuota_numero,
                        "fecha": fecha,
                        "monto": monto,
                        "estado": PagoDeuda.Estado.PENDIENTE,
                    }
                )
                total += monto

            saldo_virtual = max(Decimal("0"), saldo_virtual - monto)
            if saldo_virtual == Decimal("0"):
                break

    return cuotas, total


def calcular_interes_implicito_deuda(capital_original, total_a_pagar, numero_cuotas):
    """Estimate implicit interest and nominal/effective APR from principal and total installments."""
    try:
        capital = Decimal(str(capital_original))
        total = Decimal(str(total_a_pagar))
        cuotas = int(numero_cuotas or 0)
    except (ArithmeticError, TypeError, ValueError):
        return None
    if capital <= 0 or total <= 0 or cuotas < 1:
        return None

    dinero = Decimal("0.01")
    interes_total = max(Decimal("0.00"), (total - capital).quantize(dinero, rounding=ROUND_HALF_UP))
    porcentaje_sobrecosto = ((interes_total / capital) * Decimal("100")).quantize(dinero, rounding=ROUND_HALF_UP)

    if interes_total == 0:
        return {
            "capital_original": capital.quantize(dinero, rounding=ROUND_HALF_UP),
            "total_a_pagar": total.quantize(dinero, rounding=ROUND_HALF_UP),
            "interes_total": Decimal("0.00"),
            "porcentaje_sobrecosto": Decimal("0.00"),
            "tasa_mensual": Decimal("0.00"),
            "tasa_anual_nominal": Decimal("0.00"),
            "tasa_efectiva_anual": Decimal("0.00"),
        }

    if cuotas == 1:
        r = float(interes_total / capital)
    else:
        cuota_mensual = float(total) / cuotas
        cap_f = float(capital)
        low, high = 1e-7, 2.0
        for _ in range(60):
            mid = (low + high) / 2.0
            pv = cuota_mensual * (1.0 - (1.0 + mid) ** (-cuotas)) / mid
            if pv > cap_f:
                low = mid
            else:
                high = mid
        r = (low + high) / 2.0

    tasa_mensual = min(Decimal("999.99"), Decimal(str(r * 100)).quantize(dinero, rounding=ROUND_HALF_UP))
    tasa_anual_nominal = min(Decimal("9999.99"), Decimal(str(r * 12 * 100)).quantize(dinero, rounding=ROUND_HALF_UP))
    tasa_efectiva_anual = min(
        Decimal("9999.99"),
        Decimal(str(((1.0 + r) ** 12 - 1.0) * 100)).quantize(dinero, rounding=ROUND_HALF_UP),
    )
    return {
        "capital_original": capital.quantize(dinero, rounding=ROUND_HALF_UP),
        "total_a_pagar": total.quantize(dinero, rounding=ROUND_HALF_UP),
        "interes_total": interes_total,
        "porcentaje_sobrecosto": porcentaje_sobrecosto,
        "tasa_mensual": tasa_mensual,
        "tasa_anual_nominal": tasa_anual_nominal,
        "tasa_efectiva_anual": tasa_efectiva_anual,
    }


def _clean_task_detail(text, limit=140):
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: limit - 1].rstrip()}…"


def _task_absolute_url(path):
    from django.conf import settings

    base = str(getattr(settings, "SITE_BASE_URL", "") or "").rstrip("/")
    return f"{base}{path}" if base else path


def _core_task_item(tarea):
    from django.urls import reverse

    hora = f"{tarea.hora_programada:%H:%M}" if tarea.hora_programada else ""
    inicio = f"{tarea.fecha:%d/%m/%Y}" + (f" {hora}" if hora else "")
    return {
        "titulo": tarea.titulo,
        "hora": hora,
        "prio": "ALTA" if tarea.prioridad == Tarea.Prioridad.ALTA else "",
        "inicio": inicio,
        "limite": "",
        "estado": tarea.get_estado_display(),
        "avance": 100 if tarea.estado == Tarea.Estado.COMPLETADA else (50 if tarea.estado == Tarea.Estado.EN_PROGRESO else 0),
        "detalle": _clean_task_detail(tarea.descripcion, limit=90),
        "url": _task_absolute_url(reverse("tarea_update", args=[tarea.pk])),
    }


def _org_task_item(tarea, org_tarea_cls):
    from django.urls import reverse

    dt_main = tarea.inicio_planificado or tarea.fecha_limite
    hora = f"{timezone.localtime(dt_main):%H:%M}" if dt_main else ""
    if tarea.inicio_planificado:
        inicio = f"{timezone.localtime(tarea.inicio_planificado):%d/%m/%Y %H:%M}"
    elif tarea.fecha_planificada:
        inicio = f"{tarea.fecha_planificada:%d/%m/%Y}"
    else:
        inicio = ""
    end_dt = tarea.fin_planificado or tarea.fecha_limite
    limite = f"{timezone.localtime(end_dt):%d/%m/%Y %H:%M}" if end_dt else ""
    return {
        "titulo": tarea.titulo,
        "hora": hora,
        "prio": "ALTA" if tarea.prioridad in {org_tarea_cls.Prioridad.ALTA, org_tarea_cls.Prioridad.URGENTE} else "",
        "inicio": inicio,
        "limite": limite,
        "estado": tarea.get_estado_display(),
        "avance": tarea.progreso,
        "detalle": _clean_task_detail(tarea.descripcion, limit=90),
        "url": _task_absolute_url(reverse("organizacion:tarea_detail", args=[tarea.pk])),
    }


def _render_telegram_summary(hoy, sections):
    lines = [f"📋 <b>Tareas pendientes ({hoy:%d/%m/%Y})</b>"]
    for title, items in sections:
        if not items:
            continue
        lines.append(f"\n{title}")
        for item in items:
            hora_txt = f" · {escape(item['hora'])}" if item["hora"] else ""
            prio_txt = " [ALTA]" if item["prio"] else ""
            lines.append(
                f"• <b>{escape(item['titulo'])}</b>{hora_txt}{prio_txt} ({escape(item['estado'])} · {item['avance']}%)"
            )
            meta = []
            if item["limite"]:
                meta.append(f"Límite: {escape(item['limite'])}")
            elif item["inicio"]:
                meta.append(f"Inicio: {escape(item['inicio'])}")
            if item["detalle"]:
                meta.append(escape(item["detalle"]))
            meta.append(f"<a href=\"{escape(item['url'], quote=True)}\">Abrir</a>")
            lines.append("  " + " · ".join(meta))
    return "\n".join(lines)


def _render_plain_summary(hoy, sections):
    lines = [f"Tareas pendientes ({hoy:%d/%m/%Y})"]
    for title, items in sections:
        if not items:
            continue
        lines.append(f"\n{title}")
        for item in items:
            hora_txt = f" · {item['hora']}" if item["hora"] else ""
            lines.append(f"• {item['titulo']}{hora_txt} ({item['estado']} · {item['avance']}%)")
            meta = []
            if item["inicio"]:
                meta.append(f"Inicio: {item['inicio']}")
            if item["limite"]:
                meta.append(f"Límite: {item['limite']}")
            if item["detalle"]:
                meta.append(f"Detalle: {item['detalle']}")
            meta.append(item["url"])
            lines.append("  " + " | ".join(meta))
    return "\n".join(lines)


def _render_email_summary_html(hoy, sections):
    parts = [
        "<div style='font-family:Inter,Arial,sans-serif;color:#1e293b;max-width:760px;'>",
        f"<h2 style='margin:0 0 12px;color:#0f172a;'>Tareas pendientes ({hoy:%d/%m/%Y})</h2>",
    ]
    for title, items in sections:
        if not items:
            continue
        parts.append(f"<h3 style='margin:16px 0 8px;color:#0f172a;'>{escape(title)}</h3>")
        parts.append(
            "<table style='width:100%;border-collapse:collapse;font-size:13px;'>"
            "<thead><tr style='background:#f1f5f9;text-align:left;'>"
            "<th style='padding:8px;border:1px solid #e2e8f0;'>Tarea</th>"
            "<th style='padding:8px;border:1px solid #e2e8f0;'>Inicio</th>"
            "<th style='padding:8px;border:1px solid #e2e8f0;'>Límite</th>"
            "<th style='padding:8px;border:1px solid #e2e8f0;'>Estado</th>"
            "<th style='padding:8px;border:1px solid #e2e8f0;'>Enlace</th>"
            "</tr></thead><tbody>"
        )
        for item in items:
            det = f"<div style='color:#64748b;font-size:12px;'>{escape(item['detalle'])}</div>" if item["detalle"] else ""
            parts.append(
                "<tr>"
                f"<td style='padding:8px;border:1px solid #e2e8f0;'><strong>{escape(item['titulo'])}</strong>{det}</td>"
                f"<td style='padding:8px;border:1px solid #e2e8f0;white-space:nowrap;'>{escape(item['inicio'] or '—')}</td>"
                f"<td style='padding:8px;border:1px solid #e2e8f0;white-space:nowrap;'>{escape(item['limite'] or '—')}</td>"
                f"<td style='padding:8px;border:1px solid #e2e8f0;white-space:nowrap;'>{escape(item['estado'])} ({item['avance']}%)</td>"
                f"<td style='padding:8px;border:1px solid #e2e8f0;white-space:nowrap;'><a href='{escape(item['url'], quote=True)}'>Abrir</a></td>"
                "</tr>"
            )
        parts.append("</tbody></table>")
    parts.append("</div>")
    return "".join(parts)


def _send_task_alert(user, subject, message, *, user_config, send_telegram_fn, telegram_html=None, email_html=None):
    from django.conf import settings
    from django.core.mail import send_mail

    if user_config:
        if telegram_html:
            try:
                return ("telegram", bool(send_telegram_fn(telegram_html, config=user_config, parse_mode="HTML")))
            except TypeError:
                return ("telegram", bool(send_telegram_fn(telegram_html, config=user_config)))
        return ("telegram", bool(send_telegram_fn(message, config=user_config)))
    email = (getattr(user, "email", "") or "").strip()
    if email:
        sent = send_mail(
            subject=subject,
            message=message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[email],
            html_message=email_html,
            fail_silently=False,
        )
        return ("email", bool(sent))
    return (None, False)


def enviar_recordatorios_tareas_telegram(
    *,
    ahora=None,
    usuario=None,
    hora_resumen="07:30",
    ventana_minutos=15,
    solo_resumen=False,
    solo_previos=False,
    dry_run=False,
):
    """Sincroniza enlaces de Telegram y envía resumen matutino y avisos previos por Telegram o correo."""
    from organizacion.models import Tarea as OrgTarea

    from .telegram_config import (
        TelegramError,
        get_telegram_runtime_config,
        resolve_user_telegram_config,
        send_telegram_message,
        sync_telegram_links,
    )

    config = get_telegram_runtime_config()
    vinculados_telegram = 0
    if not dry_run and config.enabled and config.token:
        try:
            vinculados_telegram = sync_telegram_links(config=config)
        except TelegramError:
            logger.exception("Error sincronizando vínculos de Telegram")

    ahora = timezone.localtime(ahora) if ahora else timezone.localtime()
    hoy = ahora.date()
    tz = timezone.get_current_timezone()
    resume_time = hora_resumen if isinstance(hora_resumen, time) else time.fromisoformat(str(hora_resumen))
    ventana = max(1, int(ventana_minutos or 15))

    usuarios = (
        [usuario]
        if usuario is not None
        else list(get_user_model().objects.filter(is_active=True).select_related("perfil"))
    )

    resumenes_enviados = 0
    recordatorios_enviados = 0
    correos_enviados = 0
    errores = 0

    for user in usuarios:
        perfil, _ = PerfilUsuario.objects.get_or_create(usuario=user)
        if not perfil.recibir_recordatorios_telegram:
            continue
        user_config = resolve_user_telegram_config(user, config=config)
        has_email = bool((user.email or "").strip())
        if not user_config and not has_email:
            continue

        if not solo_previos and ahora.time() >= resume_time:
            if perfil.ultimo_resumen_tareas_telegram != hoy:
                pendientes = list(
                    Tarea.objects.filter(
                        usuario=user,
                        estado__in=[Tarea.Estado.PENDIENTE, Tarea.Estado.EN_PROGRESO],
                        fecha__lte=hoy,
                    ).order_by("fecha", "hora_programada", "-prioridad", "titulo")
                )
                org_activas = OrgTarea.objects.filter(usuario=user).exclude(
                    estado__in=[OrgTarea.Estado.COMPLETADA, OrgTarea.Estado.CANCELADA]
                ).prefetch_related("subtareas")
                org_hoy = list(
                    org_activas.filter(
                        Q(fecha_planificada=hoy)
                        | Q(inicio_planificado__date=hoy)
                        | Q(fecha_limite__date=hoy)
                    ).order_by("inicio_planificado", "fecha_limite", "titulo")
                )
                org_hoy_ids = {t.pk for t in org_hoy}
                org_vencidas = [
                    t
                    for t in org_activas.filter(
                        Q(fecha_limite__lt=ahora)
                        | (Q(fecha_limite__isnull=True) & Q(fecha_planificada__lt=hoy))
                    ).order_by("fecha_limite", "fecha_planificada", "titulo")
                    if t.pk not in org_hoy_ids
                ]
                org_vencidas_ids = {t.pk for t in org_vencidas}
                org_en_curso = [
                    t
                    for t in org_activas.filter(
                        Q(fecha_limite__gte=ahora)
                        & (Q(fecha_planificada__lt=hoy) | Q(inicio_planificado__date__lt=hoy))
                    ).order_by("fecha_limite", "titulo")
                    if t.pk not in org_hoy_ids and t.pk not in org_vencidas_ids
                ]
                if pendientes or org_hoy or org_vencidas or org_en_curso:
                    atrasadas = [t for t in pendientes if t.fecha < hoy]
                    de_hoy = [t for t in pendientes if t.fecha == hoy]
                    hoy_items = [_core_task_item(t) for t in de_hoy[:15]] + [
                        _org_task_item(t, OrgTarea) for t in org_hoy[:15]
                    ]
                    vencidas_items = [_core_task_item(t) for t in atrasadas[:10]] + [
                        _org_task_item(t, OrgTarea) for t in org_vencidas[:10]
                    ]
                    en_curso_items = [_org_task_item(t, OrgTarea) for t in org_en_curso[:10]]
                    sections = [
                        ("🔴 Vencidas", vencidas_items),
                        ("🗓️ Para hoy", hoy_items),
                        ("⏳ En curso", en_curso_items),
                    ]
                    message = _render_plain_summary(hoy, sections)
                    telegram_html = _render_telegram_summary(hoy, sections)
                    email_html = _render_email_summary_html(hoy, sections)
                    if dry_run:
                        resumenes_enviados += 1
                    else:
                        try:
                            channel, ok = _send_task_alert(
                                user,
                                f"Tareas pendientes ({hoy:%d/%m/%Y})",
                                message,
                                user_config=user_config,
                                send_telegram_fn=send_telegram_message,
                                telegram_html=telegram_html,
                                email_html=email_html,
                            )
                            if ok:
                                perfil.ultimo_resumen_tareas_telegram = hoy
                                perfil.save(update_fields=["ultimo_resumen_tareas_telegram", "actualizado"])
                                resumenes_enviados += 1
                                if channel == "email":
                                    correos_enviados += 1
                        except (TelegramError, Exception):
                            logger.exception("Error enviando resumen diario de tareas al usuario %s", user.pk)
                            errores += 1

        if not solo_resumen:
            proximas = Tarea.objects.filter(
                usuario=user,
                estado__in=[Tarea.Estado.PENDIENTE, Tarea.Estado.EN_PROGRESO],
                hora_programada__isnull=False,
                recordatorio_minutos_antes__isnull=False,
                recordatorio_previo_enviado_en__isnull=True,
                fecha__in=[hoy, hoy + timedelta(days=1)],
            ).order_by("fecha", "hora_programada")
            for tarea in proximas:
                scheduled_dt = timezone.make_aware(datetime.combine(tarea.fecha, tarea.hora_programada), tz)
                trigger_dt = scheduled_dt - timedelta(minutes=tarea.recordatorio_minutos_antes)
                deadline_dt = scheduled_dt + timedelta(minutes=ventana)
                if not (trigger_dt <= ahora <= deadline_dt):
                    continue
                cuando_txt = (
                    "es la hora programada"
                    if tarea.recordatorio_minutos_antes == 0
                    else f"en {tarea.recordatorio_minutos_antes} min"
                )
                lines = [
                    "⏰ Recordatorio de tarea",
                    f"• {tarea.titulo}",
                    f"• Programada: {tarea.fecha:%d/%m/%Y} a las {tarea.hora_programada:%H:%M} ({cuando_txt})",
                    f"• Prioridad: {tarea.get_prioridad_display()}",
                ]
                if tarea.descripcion:
                    lines.append(f"• Nota: {tarea.descripcion[:140]}")
                from django.urls import reverse

                lines.append(f"🔗 Ver tarea: {_task_absolute_url(reverse('tarea_update', args=[tarea.pk]))}")
                message = "\n".join(lines)
                if dry_run:
                    recordatorios_enviados += 1
                else:
                    try:
                        channel, ok = _send_task_alert(
                            user,
                            f"Recordatorio: {tarea.titulo}",
                            message,
                            user_config=user_config,
                            send_telegram_fn=send_telegram_message,
                        )
                        if ok:
                            tarea.recordatorio_previo_enviado_en = ahora
                            tarea.save(update_fields=["recordatorio_previo_enviado_en", "actualizado"])
                            recordatorios_enviados += 1
                            if channel == "email":
                                correos_enviados += 1
                    except (TelegramError, Exception):
                        logger.exception("Error enviando recordatorio de tarea %s al usuario %s", tarea.pk, user.pk)
                        errores += 1

            org_proximas = (
                OrgTarea.objects.filter(
                    usuario=user,
                    recordatorio_minutos_antes__isnull=False,
                    recordatorio_previo_enviado_en__isnull=True,
                )
                .exclude(estado__in=[OrgTarea.Estado.COMPLETADA, OrgTarea.Estado.CANCELADA])
                .filter(Q(inicio_planificado__isnull=False) | Q(fecha_limite__isnull=False))
                .prefetch_related("subtareas")
                .order_by("inicio_planificado", "fecha_limite")
            )
            for tarea in org_proximas:
                target_dt = timezone.localtime(tarea.inicio_planificado or tarea.fecha_limite)
                trigger_dt = target_dt - timedelta(minutes=tarea.recordatorio_minutos_antes)
                deadline_dt = target_dt + timedelta(minutes=ventana)
                if not (trigger_dt <= ahora <= deadline_dt):
                    continue
                cuando_txt = (
                    "es la hora programada"
                    if tarea.recordatorio_minutos_antes == 0
                    else f"en {tarea.recordatorio_minutos_antes} min"
                )
                lines = [
                    "⏰ Recordatorio de tarea",
                    f"📌 {tarea.titulo}",
                    f"🗓️ Inicio: {target_dt:%d/%m/%Y %H:%M} ({cuando_txt})",
                ]
                end_dt = tarea.fin_planificado or tarea.fecha_limite
                if end_dt and end_dt != (tarea.inicio_planificado or tarea.fecha_limite):
                    lines.append(f"⏳ Límite: {timezone.localtime(end_dt):%d/%m/%Y %H:%M}")
                lines.append(f"⚡ Prioridad: {tarea.get_prioridad_display()} · 📊 Avance: {tarea.progreso}% ({tarea.get_estado_display()})")
                detail = _clean_task_detail(tarea.descripcion, limit=220)
                if detail:
                    lines.append(f"📝 Detalle: {detail}")
                from django.urls import reverse

                lines.append(f"🔗 Ver tarea: {_task_absolute_url(reverse('organizacion:tarea_detail', args=[tarea.pk]))}")
                message = "\n".join(lines)
                if dry_run:
                    recordatorios_enviados += 1
                else:
                    try:
                        channel, ok = _send_task_alert(
                            user,
                            f"Recordatorio: {tarea.titulo}",
                            message,
                            user_config=user_config,
                            send_telegram_fn=send_telegram_message,
                        )
                        if ok:
                            tarea.recordatorio_previo_enviado_en = ahora
                            tarea.save(update_fields=["recordatorio_previo_enviado_en", "actualizada"])
                            recordatorios_enviados += 1
                            if channel == "email":
                                correos_enviados += 1
                    except (TelegramError, Exception):
                        logger.exception("Error enviando recordatorio de tarea org %s al usuario %s", tarea.pk, user.pk)
                        errores += 1

    return {
        "vinculados_telegram": vinculados_telegram,
        "resumenes_enviados": resumenes_enviados,
        "recordatorios_enviados": recordatorios_enviados,
        "correos_enviados": correos_enviados,
        "errores": errores,
    }


def enviar_resumen_mensual_finanzas(*, ahora=None, usuario=None, dry_run=False):
    """Envía el resumen de cierre del mes anterior por Telegram o correo una sola vez por mes."""
    from django.db.models.functions import Coalesce
    from django.db.models import Value

    from .telegram_config import (
        TelegramError,
        get_telegram_runtime_config,
        resolve_user_telegram_config,
        send_telegram_message,
    )

    ahora = timezone.localtime(ahora) if ahora else timezone.localtime()
    hoy = ahora.date()
    prev_end = hoy.replace(day=1) - timedelta(days=1)
    prev_start = prev_end.replace(day=1)
    month_key = prev_start.strftime("%Y-%m")

    two_months_end = prev_start - timedelta(days=1)
    two_months_start = two_months_end.replace(day=1)

    config = get_telegram_runtime_config()
    usuarios = (
        [usuario]
        if usuario is not None
        else list(get_user_model().objects.filter(is_active=True).select_related("perfil"))
    )

    enviados = 0
    correos = 0
    errores = 0
    analisis_url = _task_absolute_url("/analisis/")

    for user in usuarios:
        perfil, _ = PerfilUsuario.objects.get_or_create(usuario=user)
        if not perfil.recibir_recordatorios_telegram or perfil.ultimo_resumen_mensual_enviado == month_key:
            continue
        user_config = resolve_user_telegram_config(user, config=config)
        has_email = bool((user.email or "").strip())
        if not user_config and not has_email:
            continue

        movs = MovimientoFinanciero.objects.filter(
            usuario=user,
            estado=MovimientoFinanciero.Estado.CONFIRMADO,
            ajuste_saldo__isnull=True,
            fecha__range=(prev_start, prev_end),
        )
        if not movs.exists():
            continue

        incomes = movs.filter(tipo=MovimientoFinanciero.Tipo.INGRESO).aggregate(total=Sum("monto"))["total"] or Decimal("0")
        expenses = (
            movs.filter(tipo=MovimientoFinanciero.Tipo.GASTO)
            .exclude(metodo_pago__tipo=MetodoPago.Tipo.CREDITO)
            .aggregate(total=Sum("monto"))["total"]
            or Decimal("0")
        )
        debt_paid = PagoDeuda.objects.filter(
            deuda__usuario=user,
            estado=PagoDeuda.Estado.CONFIRMADO,
            fecha__range=(prev_start, prev_end),
        ).aggregate(total=Sum("monto"))["total"] or Decimal("0")
        net = incomes - expenses - debt_paid

        prev2_movs = MovimientoFinanciero.objects.filter(
            usuario=user,
            estado=MovimientoFinanciero.Estado.CONFIRMADO,
            ajuste_saldo__isnull=True,
            fecha__range=(two_months_start, two_months_end),
        )
        prev2_in = prev2_movs.filter(tipo=MovimientoFinanciero.Tipo.INGRESO).aggregate(total=Sum("monto"))["total"] or Decimal("0")
        prev2_out = (
            prev2_movs.filter(tipo=MovimientoFinanciero.Tipo.GASTO)
            .exclude(metodo_pago__tipo=MetodoPago.Tipo.CREDITO)
            .aggregate(total=Sum("monto"))["total"]
            or Decimal("0")
        )
        prev2_debt = PagoDeuda.objects.filter(
            deuda__usuario=user,
            estado=PagoDeuda.Estado.CONFIRMADO,
            fecha__range=(two_months_start, two_months_end),
        ).aggregate(total=Sum("monto"))["total"] or Decimal("0")
        prev2_net = prev2_in - prev2_out - prev2_debt
        diff_net = net - prev2_net

        top_cat = (
            movs.filter(tipo=MovimientoFinanciero.Tipo.GASTO)
            .annotate(cat_name=Coalesce("categoria__parent__nombre", "categoria__nombre", Value("Sin categoría")))
            .values("cat_name")
            .annotate(total=Sum("monto"))
            .order_by("-total")
            .first()
        )
        top_cat_txt = f"{top_cat['cat_name']} (${top_cat['total']:.2f})" if top_cat else "Sin gastos registrados"
        diff_txt = f"+${diff_net:.2f}" if diff_net >= 0 else f"-${abs(diff_net):.2f}"

        plain_msg = "\n".join([
            f"Cierre de mes ({month_key})",
            f"• Lo que entró: ${incomes:.2f}",
            f"• Lo que gastaste: ${expenses:.2f}",
            f"• Pagado a deudas: ${debt_paid:.2f}",
            f"• Lo que te quedó: ${net:.2f} (vs. mes previo: {diff_txt})",
            f"• Categoría #1: {top_cat_txt}",
            f"Ver análisis completo: {analisis_url}",
        ])
        tg_html = "\n".join([
            f"📊 <b>Cierre de mes ({escape(month_key)})</b>",
            f"• <b>Entró:</b> ${incomes:.2f} | <b>Gastaste:</b> ${expenses:.2f}",
            f"• <b>Deudas pagadas:</b> ${debt_paid:.2f}",
            f"• <b>Te quedó:</b> ${net:.2f} (vs. mes previo: {escape(diff_txt)})",
            f"• <b>Mayor gasto:</b> {escape(top_cat_txt)}",
            f"<a href=\"{escape(analisis_url, quote=True)}\">Ver análisis completo</a>",
        ])
        email_html = (
            "<div style='font-family:Inter,Arial,sans-serif;color:#1e293b;max-width:600px;'>"
            f"<h2>Cierre de mes ({escape(month_key)})</h2>"
            "<table style='width:100%;border-collapse:collapse;font-size:14px;'>"
            f"<tr><td style='padding:8px;border:1px solid #e2e8f0;'>Lo que entró</td><td style='padding:8px;border:1px solid #e2e8f0;text-align:right;'><strong>${incomes:.2f}</strong></td></tr>"
            f"<tr><td style='padding:8px;border:1px solid #e2e8f0;'>Lo que gastaste</td><td style='padding:8px;border:1px solid #e2e8f0;text-align:right;'><strong>${expenses:.2f}</strong></td></tr>"
            f"<tr><td style='padding:8px;border:1px solid #e2e8f0;'>Pagado a deudas</td><td style='padding:8px;border:1px solid #e2e8f0;text-align:right;'><strong>${debt_paid:.2f}</strong></td></tr>"
            f"<tr style='background:#f8fafc;'><td style='padding:8px;border:1px solid #e2e8f0;'><strong>Lo que te quedó</strong></td><td style='padding:8px;border:1px solid #e2e8f0;text-align:right;'><strong>${net:.2f}</strong> ({escape(diff_txt)} vs. mes previo)</td></tr>"
            f"<tr><td style='padding:8px;border:1px solid #e2e8f0;'>Categoría #1</td><td style='padding:8px;border:1px solid #e2e8f0;text-align:right;'>{escape(top_cat_txt)}</td></tr>"
            "</table>"
            f"<p style='margin-top:14px;'><a href='{escape(analisis_url, quote=True)}'>Ver análisis completo</a></p>"
            "</div>"
        )
        if dry_run:
            enviados += 1
        else:
            try:
                channel, ok = _send_task_alert(
                    user,
                    f"Cierre financiero de {month_key}",
                    plain_msg,
                    user_config=user_config,
                    send_telegram_fn=send_telegram_message,
                    telegram_html=tg_html,
                    email_html=email_html,
                )
                if ok:
                    perfil.ultimo_resumen_mensual_enviado = month_key
                    perfil.save(update_fields=["ultimo_resumen_mensual_enviado", "actualizado"])
                    enviados += 1
                    if channel == "email":
                        correos += 1
            except (TelegramError, Exception):
                logger.exception("Error enviando resumen mensual al usuario %s", user.pk)
                errores += 1

    return {"resumenes_enviados": enviados, "correos_enviados": correos, "errores": errores}
