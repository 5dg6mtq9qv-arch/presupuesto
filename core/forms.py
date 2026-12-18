import calendar
import os
from decimal import Decimal
from urllib.parse import urlsplit

from django import forms
from django.core.exceptions import ValidationError
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import PasswordChangeForm, SetPasswordForm, UserCreationForm
from django.contrib.auth.models import Permission
from django.contrib.auth.password_validation import validate_password
from django.utils import timezone
from PIL import Image, UnidentifiedImageError

from .models import (
    Acreedor,
    CapturaComprobante,
    Categoria,
    ConfiguracionApoyo,
    ConfiguracionCorreo,
    ConfiguracionIA,
    ConfiguracionTelegram,
    CuentaFinanciera,
    Deuda,
    Etiqueta,
    ImportacionBancaria,
    MetodoPago,
    MovimientoFinanciero,
    MovimientoRecurrente,
    ObjetivoFinanciero,
    PagoDeuda,
    PerfilUsuario,
    PlantillaMovimiento,
    PresupuestoMensual,
    Tarea,
    TransferenciaCuenta,
)

User = get_user_model()

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
COMPROBANTE_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png", ".webp"}


def _validate_uploaded_attachment(uploaded_file, *, allowed_extensions, max_bytes, allow_pdf=False):
    if not uploaded_file:
        return uploaded_file
    if getattr(uploaded_file, "size", 0) > max_bytes:
        max_mb = max_bytes // (1024 * 1024)
        raise ValidationError(f"El archivo supera el límite permitido de {max_mb} MB.")
    ext = os.path.splitext(getattr(uploaded_file, "name", "") or "")[1].lower()
    if ext not in allowed_extensions:
        raise ValidationError(
            "Formato de archivo no permitido. Usa una imagen válida"
            + (" o un PDF." if allow_pdf else ".")
        )
    if ext == ".pdf":
        if not allow_pdf:
            raise ValidationError("Formato de archivo no permitido. Usa una imagen válida.")
        pos = uploaded_file.tell() if hasattr(uploaded_file, "tell") else None
        try:
            header = uploaded_file.read(5)
        finally:
            if pos is not None and hasattr(uploaded_file, "seek"):
                uploaded_file.seek(pos)
        if not header.startswith(b"%PDF-"):
            raise ValidationError("El archivo PDF no es válido o está dañado.")
        return uploaded_file

    pos = uploaded_file.tell() if hasattr(uploaded_file, "tell") else None
    try:
        with Image.open(uploaded_file) as img:
            img.verify()
    except (UnidentifiedImageError, OSError, ValueError):
        raise ValidationError("El archivo no es una imagen válida.")
    finally:
        if pos is not None and hasattr(uploaded_file, "seek"):
            uploaded_file.seek(pos)
    return uploaded_file


def _organization_permission():
    return Permission.objects.get(
        content_type__app_label="organizacion",
        codename="access_organization",
    )


def _save_organization_access(user, enabled):
    permission = _organization_permission()
    if enabled:
        user.user_permissions.add(permission)
    else:
        user.user_permissions.remove(permission)


def _normalize_decimal_value(value):
    if not isinstance(value, str):
        return value
    normalized = value.strip().replace(" ", "")
    if "," in normalized and "." in normalized:
        if normalized.rfind(",") > normalized.rfind("."):
            normalized = normalized.replace(".", "").replace(",", ".")
        else:
            normalized = normalized.replace(",", "")
    elif "," in normalized:
        normalized = normalized.replace(",", ".")
    return normalized


class FlexibleDecimalField(forms.DecimalField):
    """Accept decimal comma or point without relying on browser locale."""

    def to_python(self, value):
        return super().to_python(_normalize_decimal_value(value))


def enable_flexible_decimal_inputs(fields):
    for field in fields.values():
        if not isinstance(field, forms.DecimalField):
            continue
        if not isinstance(field, FlexibleDecimalField):
            field.__class__ = FlexibleDecimalField
        if isinstance(field.widget, forms.NumberInput) and not field.widget.is_hidden:
            attrs = dict(field.widget.attrs)
            attrs.pop("step", None)
            attrs["inputmode"] = "decimal"
            attrs["data-decimal-input"] = ""
            field.widget = forms.TextInput(attrs=attrs)


class ContactoForm(forms.Form):
    TIPO_CHOICES = [
        ("sugerencia", "Sugerencia"),
        ("problema", "Reportar un problema"),
        ("pregunta", "Pregunta o ayuda"),
    ]

    tipo = forms.ChoiceField(label="¿En qué podemos ayudarte?", choices=TIPO_CHOICES)
    asunto = forms.CharField(
        label="Asunto",
        max_length=120,
        widget=forms.TextInput(attrs={"placeholder": "Resume tu mensaje"}),
    )
    mensaje = forms.CharField(
        label="Mensaje",
        min_length=10,
        max_length=3000,
        widget=forms.Textarea(
            attrs={"rows": 7, "placeholder": "Cuéntanos tu sugerencia, duda o problema con el mayor detalle posible."}
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-select" if isinstance(field.widget, forms.Select) else "form-control"


class ConfiguracionCorreoForm(forms.ModelForm):
    password = forms.CharField(
        label="Contraseña del buzón",
        required=False,
        widget=forms.PasswordInput(
            render_value=False,
            attrs={"autocomplete": "new-password", "placeholder": "Déjala vacía para conservarla"},
        ),
        help_text="Se guarda cifrada y nunca vuelve a mostrarse.",
    )
    eliminar_password = forms.BooleanField(
        label="Eliminar la contraseña guardada",
        required=False,
    )

    class Meta:
        model = ConfiguracionCorreo
        fields = [
            "servidor",
            "puerto",
            "usuario",
            "remitente",
            "destinatario_solicitudes",
            "destinatario_prueba",
            "usar_ssl",
            "usar_tls",
            "timeout_segundos",
            "activo",
        ]
        labels = {
            "servidor": "Servidor SMTP",
            "puerto": "Puerto",
            "usuario": "Correo del buzón",
            "remitente": "Remitente visible",
            "destinatario_prueba": "Enviar prueba a",
            "destinatario_solicitudes": "Avisar nuevas solicitudes a",
            "timeout_segundos": "Tiempo máximo de espera",
            "activo": "Activar el envío de correos",
        }
        help_texts = {
            "usuario": "Usa la dirección completa, por ejemplo contacto@felixiot.site.",
            "destinatario_prueba": "Necesario únicamente al usar «Guardar y enviar prueba».",
            "destinatario_solicitudes": "Recibirá un enlace seguro para revisar y decidir cada alta.",
            "timeout_segundos": "Entre 5 y 60 segundos.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs["class"] = "form-check-input"
            else:
                field.widget.attrs["class"] = "form-control"

    def clean(self):
        cleaned_data = super().clean()
        password = cleaned_data.get("password") or ""
        clear_password = cleaned_data.get("eliminar_password", False)
        if password and clear_password:
            self.add_error("eliminar_password", "Elige entre reemplazar o eliminar la contraseña.")
        elif password:
            self.instance.set_password(password)
        elif clear_password:
            self.instance.set_password("")
        if cleaned_data.get("activo") and not self.instance.password_cifrada:
            self.add_error("password", "Configura la contraseña antes de activar el correo.")
        return cleaned_data


class ConfiguracionTelegramForm(forms.ModelForm):
    token = forms.CharField(
        label="Token del bot",
        required=False,
        widget=forms.PasswordInput(
            render_value=False,
            attrs={"autocomplete": "new-password", "placeholder": "Déjalo vacío para conservarlo"},
        ),
        help_text="Se guarda cifrado y nunca vuelve a mostrarse.",
    )
    eliminar_token = forms.BooleanField(
        label="Eliminar el token guardado",
        required=False,
    )

    class Meta:
        model = ConfiguracionTelegram
        fields = ["chat_id", "timeout_segundos", "activo"]
        labels = {
            "chat_id": "Chat ID de destino",
            "timeout_segundos": "Tiempo máximo de espera",
            "activo": "Activar alertas por Telegram",
        }
        help_texts = {
            "chat_id": "Usa el ID numérico del chat o grupo, o @usuario para un canal donde el bot pueda escribir.",
            "timeout_segundos": "Entre 5 y 60 segundos.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs["class"] = "form-check-input"
            else:
                field.widget.attrs["class"] = "form-control"

    def clean(self):
        cleaned_data = super().clean()
        token = (cleaned_data.get("token") or "").strip()
        clear_token = cleaned_data.get("eliminar_token", False)
        if token and clear_token:
            self.add_error("eliminar_token", "Elige entre reemplazar o eliminar el token.")
        elif token:
            self.instance.set_token(token)
        elif clear_token:
            self.instance.set_token("")
        if cleaned_data.get("activo") and not self.instance.token_cifrado:
            self.add_error("token", "Configura el token antes de activar Telegram.")
        return cleaned_data


class ConfiguracionApoyoForm(forms.ModelForm):
    class Meta:
        model = ConfiguracionApoyo
        fields = ["paypal_url", "activo"]
        widgets = {
            "paypal_url": forms.URLInput(
                attrs={"placeholder": "https://paypal.me/tuusuario", "autocomplete": "url"}
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs["class"] = "form-check-input"
            else:
                field.widget.attrs["class"] = "form-control"

    def clean_paypal_url(self):
        value = (self.cleaned_data.get("paypal_url") or "").strip()
        if not value:
            return ""
        parsed = urlsplit(value)
        hostname = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not (
            hostname in {"paypal.com", "paypal.me"}
            or hostname.endswith(".paypal.com")
            or hostname.endswith(".paypal.me")
        ):
            raise forms.ValidationError("Ingresa un enlace HTTPS oficial de PayPal o PayPal.Me.")
        return value


class ObjetivoFinancieroForm(forms.ModelForm):
    class Meta:
        model = ObjetivoFinanciero
        fields = ["nombre", "tipo", "monto_objetivo", "monto_actual", "fecha_objetivo", "prioridad", "descripcion"]
        labels = {
            "monto_objetivo": "Meta",
            "monto_actual": "Avance actual",
            "fecha_objetivo": "Fecha objetivo",
            "prioridad": "Prioridad (1–5)",
        }
        widgets = {
            "monto_objetivo": forms.NumberInput(attrs={"step": "0.01", "min": "0.01"}),
            "monto_actual": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "fecha_objetivo": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "prioridad": forms.NumberInput(attrs={"min": "1", "max": "5"}),
            "descripcion": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        enable_flexible_decimal_inputs(self.fields)
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-select" if isinstance(field.widget, forms.Select) else "form-control"

    def clean_prioridad(self):
        value = self.cleaned_data["prioridad"]
        if not 1 <= value <= 5:
            raise forms.ValidationError("La prioridad debe estar entre 1 y 5.")
        return value


AI_MODEL_OPTIONS = {
    "openai": [
        ("gpt-4.1-mini", "GPT-4.1 Mini — recomendado, rápido y económico"),
        ("gpt-4.1", "GPT-4.1 — mayor capacidad"),
        ("gpt-4o-mini", "GPT-4o Mini — económico"),
        ("gpt-4o", "GPT-4o — uso general"),
    ],
    "anthropic": [
        ("claude-sonnet-5", "Claude Sonnet 5 — recomendado"),
        ("claude-haiku-5-5", "Claude Haiku 5.5 — nuevo, rápido y económico"),
        ("claude-sonnet-4-6", "Claude Sonnet 4.6 — estable"),
        ("claude-opus-5", "Claude Opus 5 — máxima capacidad"),
        ("claude-haiku-4-5-20251001", "Claude Haiku 4.5 — heredado"),
    ],
    "gemini": [
        ("gemini-3.8-flash", "Gemini 3.8 Flash — recomendado"),
        ("gemini-3.7-flash", "Gemini 3.7 Flash"),
        ("gemini-3.5-flash-lite", "Gemini 3.5 Flash-Lite — menor costo"),
        ("gemini-2.5-flash", "Gemini 2.5 Flash — proyectos existentes"),
        ("gemini-2.5-flash-lite", "Gemini 2.5 Flash-Lite — proyectos existentes"),
        ("gemini-2.5-pro", "Gemini 2.5 Pro — proyectos existentes"),
    ],
    "groq": [
        ("openai/gpt-oss-20b", "GPT-OSS 20B — recomendado, muy rápido"),
        ("openai/gpt-oss-120b", "GPT-OSS 120B — mayor capacidad"),
        ("llama-3.3-70b-versatile", "Llama 3.3 70B — versátil"),
        ("llama-3.1-8b-instant", "Llama 3.1 8B — máxima velocidad"),
    ],
    "bedrock": [
        ("us.amazon.ergo-1.0", "Amazon Ergo 1.0 (US) — recomendado en Bedrock"),
        ("global.amazon.ergo-1.0", "Amazon Ergo 1.0 (Global) — enrutamiento global"),
        ("amazon.ergo-1.0", "Amazon Ergo 1.0 — modelo base"),
    ],
    "openrouter": [
        ("amazon/ergo-1.0", "Amazon Ergo 1.0 (OpenRouter) — recomendado"),
    ],
}


class ConfiguracionIAForm(forms.ModelForm):
    """Formulario sencillo para conectar el proveedor sin entrar a Django Admin."""

    api_key = forms.CharField(
        label="Clave de API",
        required=False,
        widget=forms.PasswordInput(
            render_value=False,
            attrs={
                "autocomplete": "off",
                "placeholder": "Pega aquí tu clave privada",
                "data-lpignore": "true",
                "data-1p-ignore": "true",
                "data-bwignore": "true",
                "spellcheck": "false",
                "readonly": "readonly",
            },
        ),
        help_text="Se guarda cifrada. Si ya existe una, deja este campo vacío para conservarla.",
    )

    class Meta:
        model = ConfiguracionIA
        fields = ["proveedor", "api_key", "modelo", "url_base", "timeout_segundos", "activo"]
        labels = {
            "proveedor": "¿Con qué servicio quieres conectar?",
            "modelo": "Modelo",
            "url_base": "Dirección de la API",
            "timeout_segundos": "Tiempo máximo de espera",
            "activo": "Activar el asistente al guardar",
        }
        help_texts = {
            "modelo": "Se completa automáticamente al elegir un proveedor.",
            "url_base": "Solo necesitas cambiarla si usas un servicio personalizado.",
            "timeout_segundos": "Entre 5 y 60 segundos.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.original_model = self.instance.modelo if self.instance and self.instance.pk else ""
        self.original_provider = self.instance.proveedor if self.instance and self.instance.pk else ""
        self.fields["modelo"].widget = forms.HiddenInput()
        for field in self.fields.values():
            widget = field.widget
            current = widget.attrs.get("class", "")
            css = "form-check-input" if isinstance(widget, forms.CheckboxInput) else (
                "form-select" if isinstance(widget, forms.Select) else "form-control"
            )
            widget.attrs["class"] = f"{current} {css}".strip()

    def clean(self):
        cleaned_data = super().clean()
        token = (cleaned_data.get("api_key") or "").strip()
        provider = cleaned_data.get("proveedor")
        model = (cleaned_data.get("modelo") or "").strip()
        if token:
            self.instance.set_api_key(token)
        if self.original_provider and provider != self.original_provider and not token:
            self.add_error("api_key", "Al cambiar de proveedor debes pegar una clave de API de ese servicio.")
        known_models = {
            value
            for options in AI_MODEL_OPTIONS.values()
            for value, _label in options
        }
        provider_models = {value for value, _label in AI_MODEL_OPTIONS.get(provider, [])}
        if (
            provider != ConfiguracionIA.Proveedor.PERSONALIZADO
            and model in known_models
            and model not in provider_models
        ):
            self.add_error("modelo", "Ese modelo pertenece a otro proveedor. Vuelve a seleccionarlo para sincronizar el proveedor.")
        if cleaned_data.get("activo") and not (token or self.instance.tiene_api_key):
            self.add_error("api_key", "Pega una clave de API para poder activar y probar el asistente.")
        return cleaned_data


FINANCIAL_CATEGORY_TYPES = [
    Categoria.Tipo.FINANZAS,
]


def add_months(fecha, months):
    month_index = fecha.month - 1 + int(months)
    year = fecha.year + month_index // 12
    month = month_index % 12 + 1
    day = min(fecha.day, calendar.monthrange(year, month)[1])
    return fecha.replace(year=year, month=month, day=day)


def get_general_subcategory(parent):
    general = Categoria.objects.filter(
        usuario=parent.usuario,
        tipo=parent.tipo,
        parent=parent,
        nombre__iexact="General",
    ).order_by("pk").first()
    if general:
        return general

    return Categoria.objects.create(
        usuario=parent.usuario,
        tipo=parent.tipo,
        parent=parent,
        nombre="General",
        color=parent.color,
    )


def get_general_account(user):
    account = CuentaFinanciera.objects.filter(
        usuario=user,
        nombre__iexact="General",
    ).order_by("pk").first()
    if account:
        return account

    return CuentaFinanciera.objects.create(
        usuario=user,
        nombre="General",
        tipo=CuentaFinanciera.Tipo.OTRO,
        color="#64748b",
    )


class UserScopedModelForm(forms.ModelForm):
    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        enable_flexible_decimal_inputs(self.fields)
        for field in self.fields.values():
            widget = field.widget
            css_class = widget.attrs.get("class", "")

            if isinstance(widget, forms.Select):
                bootstrap_class = "form-select"
            elif isinstance(widget, forms.ColorInput):
                bootstrap_class = "form-control form-control-color"
            elif isinstance(widget, forms.CheckboxInput):
                bootstrap_class = "form-check-input"
            else:
                bootstrap_class = "form-control"

            widget.attrs["class"] = f"{css_class} {bootstrap_class}".strip()


class ParentCategorySelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        instance = getattr(value, "instance", None)
        if instance and instance.parent_id:
            option["attrs"]["data-parent"] = str(instance.parent_id)
        return option


class MetodoPagoSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        instance = getattr(value, "instance", None)
        if instance:
            option["attrs"]["data-tipo"] = instance.tipo
        return option


class EtiquetaSelectMultiple(forms.SelectMultiple):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        instance = getattr(value, "instance", None)
        if instance:
            option["attrs"]["data-color"] = instance.color or "#6366f1"
        return option


class BootstrapFormMixin:
    def apply_bootstrap_classes(self):
        enable_flexible_decimal_inputs(self.fields)
        for field in self.fields.values():
            widget = field.widget
            css_class = widget.attrs.get("class", "")

            if isinstance(widget, forms.CheckboxInput):
                bootstrap_class = "form-check-input"
            elif isinstance(widget, forms.Select):
                bootstrap_class = "form-select"
            else:
                bootstrap_class = "form-control"

            widget.attrs["class"] = f"{css_class} {bootstrap_class}".strip()


class UsuarioCreateForm(BootstrapFormMixin, forms.ModelForm):
    password1 = forms.CharField(label="Contraseña", widget=forms.PasswordInput)
    password2 = forms.CharField(label="Confirmar contraseña", widget=forms.PasswordInput)
    puede_usar_asistente_ia = forms.BooleanField(
        label="Autorizar asistente de IA",
        required=False,
        help_text="Permite consultar el asistente externo y consumir la cuota configurada.",
    )
    puede_usar_organizacion = forms.BooleanField(
        label="Habilitar Organización y tareas",
        required=False,
        help_text="Muestra el módulo privado de tareas, subtareas, tablero Kanban y calendario.",
    )

    class Meta:
        model = User
        fields = ["username", "first_name", "last_name", "email", "is_active"]
        labels = {
            "username": "Usuario",
            "first_name": "Nombre",
            "last_name": "Apellido",
            "email": "Correo",
            "is_active": "Activo",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["is_active"].initial = True
        self.apply_bootstrap_classes()

    def clean(self):
        cleaned_data = super().clean()
        password1 = cleaned_data.get("password1")
        password2 = cleaned_data.get("password2")

        if password1 and password2 and password1 != password2:
            self.add_error("password2", "Las contraseñas no coinciden.")
        if password1:
            try:
                validate_password(password1, self.instance)
            except forms.ValidationError as error:
                self.add_error("password1", error)

        return cleaned_data

    def save(self, commit=True):
        user = super().save(commit=False)
        user.set_password(self.cleaned_data["password1"])
        if commit:
            user.save()
            PerfilUsuario.objects.update_or_create(
                usuario=user,
                defaults={"puede_usar_asistente_ia": self.cleaned_data.get("puede_usar_asistente_ia", False)},
            )
            _save_organization_access(user, self.cleaned_data.get("puede_usar_organizacion", False))
        return user


class RegistroUsuarioForm(BootstrapFormMixin, UserCreationForm):
    acepto_privacidad = forms.BooleanField(
        required=True,
        label="Acepto el Acuerdo de Privacidad, Confidencialidad y Términos de Uso.",
        error_messages={
            "required": "Debes aceptar el Acuerdo de Privacidad, Confidencialidad y Términos de Uso para continuar."
        },
    )

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("username", "first_name", "last_name", "email")
        labels = {
            "username": "Usuario",
            "first_name": "Nombre",
            "last_name": "Apellido",
            "email": "Correo electrónico",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["email"].required = True
        self.apply_bootstrap_classes()

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("Ya existe una cuenta asociada a este correo electrónico.")
        return email


class UsuarioUpdateForm(BootstrapFormMixin, forms.ModelForm):
    puede_usar_asistente_ia = forms.BooleanField(
        label="Autorizar asistente de IA",
        required=False,
        help_text="Permite consultar el asistente externo y consumir la cuota configurada.",
    )
    puede_usar_organizacion = forms.BooleanField(
        label="Habilitar Organización y tareas",
        required=False,
        help_text="Muestra el módulo privado de tareas, subtareas, tablero Kanban y calendario.",
    )

    class Meta:
        model = User
        fields = ["username", "first_name", "last_name", "email", "is_active"]
        labels = {
            "username": "Usuario",
            "first_name": "Nombre",
            "last_name": "Apellido",
            "email": "Correo",
            "is_active": "Activo",
        }

    def __init__(self, *args, disable_is_active=False, **kwargs):
        super().__init__(*args, **kwargs)
        perfil = PerfilUsuario.objects.filter(usuario=self.instance).first() if self.instance.pk else None
        self.fields["puede_usar_asistente_ia"].initial = bool(perfil and perfil.puede_usar_asistente_ia)
        self.fields["puede_usar_organizacion"].initial = bool(
            self.instance.pk
            and self.instance.user_permissions.filter(
                content_type__app_label="organizacion",
                codename="access_organization",
            ).exists()
        )
        if disable_is_active:
            self.fields["is_active"].disabled = True
            self.fields["is_active"].help_text = "No puedes desactivar tu propio usuario."
        self.apply_bootstrap_classes()

    def save(self, commit=True):
        user = super().save(commit=commit)
        if commit:
            PerfilUsuario.objects.update_or_create(
                usuario=user,
                defaults={"puede_usar_asistente_ia": self.cleaned_data.get("puede_usar_asistente_ia", False)},
            )
            _save_organization_access(user, self.cleaned_data.get("puede_usar_organizacion", False))
        return user


class UsuarioPasswordForm(BootstrapFormMixin, SetPasswordForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.apply_bootstrap_classes()

    def clean_imagen(self):
        return _validate_uploaded_attachment(
            self.cleaned_data.get("imagen"),
            allowed_extensions=IMAGE_EXTENSIONS,
            max_bytes=5 * 1024 * 1024,
            allow_pdf=False,
        )


class MiPasswordChangeForm(BootstrapFormMixin, PasswordChangeForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.apply_bootstrap_classes()

    def clean_imagen(self):
        return _validate_uploaded_attachment(
            self.cleaned_data.get("imagen"),
            allowed_extensions=IMAGE_EXTENSIONS,
            max_bytes=5 * 1024 * 1024,
            allow_pdf=False,
        )


class PerfilCuentaForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = User
        fields = ["username", "first_name", "last_name", "email"]
        labels = {
            "username": "Usuario",
            "first_name": "Nombre",
            "last_name": "Apellido",
            "email": "Correo",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.apply_bootstrap_classes()

    def clean_imagen(self):
        return _validate_uploaded_attachment(
            self.cleaned_data.get("imagen"),
            allowed_extensions=IMAGE_EXTENSIONS,
            max_bytes=5 * 1024 * 1024,
            allow_pdf=False,
        )


class PerfilUsuarioForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = PerfilUsuario
        fields = ["imagen", "telefono", "recibir_recordatorios_telegram"]
        labels = {
            "imagen": "Imagen",
            "telefono": "Teléfono",
            "recibir_recordatorios_telegram": "Recibir recordatorios de tareas (Telegram o correo)",
        }
        widgets = {
            "imagen": forms.ClearableFileInput(attrs={"accept": "image/*"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.apply_bootstrap_classes()

    def clean_imagen(self):
        return _validate_uploaded_attachment(
            self.cleaned_data.get("imagen"),
            allowed_extensions=IMAGE_EXTENSIONS,
            max_bytes=5 * 1024 * 1024,
            allow_pdf=False,
        )


class CategoriaForm(UserScopedModelForm):
    class Meta:
        model = Categoria
        fields = ["nombre", "color"]
        widgets = {
            "color": forms.ColorInput(attrs={"value": "#4f46e5", "title": "Elige un color"}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, user=user, **kwargs)

    def clean(self):
        cleaned_data = super().clean()
        nombre = cleaned_data.get("nombre")
        if nombre and Categoria.objects.filter(
            usuario=self.user,
            parent=self.instance.parent,
            tipo=self.instance.tipo or Categoria.Tipo.FINANZAS,
            nombre__iexact=nombre,
        ).exclude(pk=self.instance.pk).exists():
            self.add_error("nombre", "Ya existe.")

        return cleaned_data


class CategoriaPrincipalForm(UserScopedModelForm):
    class Meta:
        model = Categoria
        fields = ["nombre", "color"]
        widgets = {
            "color": forms.ColorInput(attrs={"value": "#ef4444", "title": "Elige un color"}),
        }

    def clean_nombre(self):
        nombre = self.cleaned_data["nombre"]
        if Categoria.objects.filter(
            usuario=self.user,
            tipo=Categoria.Tipo.FINANZAS,
            parent__isnull=True,
            nombre__iexact=nombre,
        ).exists():
            raise forms.ValidationError("Ya existe.")
        return nombre

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.tipo = Categoria.Tipo.FINANZAS
        instance.parent = None
        if commit:
            instance.save()
            get_general_subcategory(instance)
            self.save_m2m()
        return instance


class SubcategoriaForm(UserScopedModelForm):
    class Meta:
        model = Categoria
        fields = ["parent", "nombre", "color"]
        labels = {
            "parent": "Categoría",
            "nombre": "Subcategoría",
        }
        widgets = {
            "color": forms.ColorInput(attrs={"value": "#ef4444", "title": "Elige un color"}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, user=user, **kwargs)
        self.fields["parent"].queryset = Categoria.objects.filter(
            usuario=user,
            tipo=Categoria.Tipo.FINANZAS,
            parent__isnull=True,
        ).order_by("nombre")
        self.fields["parent"].empty_label = "Selecciona una categoría"

    def clean_parent(self):
        parent = self.cleaned_data.get("parent")
        if not parent:
            raise forms.ValidationError("Selecciona una categoría.")
        if parent.parent_id:
            raise forms.ValidationError("Selecciona una categoría principal.")
        return parent

    def clean(self):
        cleaned_data = super().clean()
        parent = cleaned_data.get("parent")
        nombre = cleaned_data.get("nombre")
        if parent and nombre and Categoria.objects.filter(
            usuario=self.user,
            tipo=Categoria.Tipo.FINANZAS,
            parent=parent,
            nombre__iexact=nombre,
        ).exists():
            self.add_error("nombre", "Ya existe.")
        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.tipo = Categoria.Tipo.FINANZAS
        if not instance.color and instance.parent_id:
            instance.color = instance.parent.color
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class TareaForm(UserScopedModelForm):
    class Meta:
        model = Tarea
        fields = [
            "titulo",
            "descripcion",
            "categoria",
            "prioridad",
            "fecha",
            "hora_programada",
            "recordatorio_minutos_antes",
        ]
        widgets = {
            "fecha": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "hora_programada": forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, user=user, **kwargs)
        self.fields["categoria"].label = "Categoría"
        self.fields["categoria"].queryset = Categoria.objects.filter(
            usuario=user,
            tipo=Categoria.Tipo.TAREA,
        )
        self.fields["recordatorio_minutos_antes"].choices = [
            ("", "Solo resumen del día"),
            *Tarea.RECORDATORIO_CHOICES,
        ]
        if not self.is_bound and not self.instance.pk:
            self.fields["fecha"].initial = timezone.localdate().isoformat()


class MovimientoFinancieroForm(UserScopedModelForm):
    nuevo_acreedor_credito = forms.CharField(
        label="Nuevo acreedor",
        max_length=120,
        required=False,
        help_text="Ej.: Visa Pichincha, Mastercard Pacífico o la tienda que te dio el crédito.",
    )
    guardar_como_atajo = forms.BooleanField(
        label="Guardar como atajo frecuente",
        required=False,
        help_text="Guárdalo para precargarlo en 1 clic la próxima vez.",
    )
    nombre_atajo = forms.CharField(
        label="Nombre del atajo",
        max_length=80,
        required=False,
        help_text="Opcional: ej. Pasaje bus. Si lo dejas vacío se usa la descripción.",
    )

    class Meta:
        model = MovimientoFinanciero
        fields = ["tipo", "categoria", "cuenta", "metodo_pago", "acreedor_credito", "nuevo_acreedor_credito", "numero_cuotas_credito", "etiquetas", "monto", "fecha", "fecha_pago", "concepto", "comprobante"]
        labels = {
            "tipo": "Tipo",
            "categoria": "Categoría",
            "concepto": "Descripción",
            "comprobante": "Comprobante",
            "metodo_pago": "Método de pago",
            "fecha": "Fecha de compra",
            "fecha_pago": "Fecha máxima de pago",
            "acreedor_credito": "Acreedor",
            "numero_cuotas_credito": "Número de cuotas",
        }
        help_texts = {
            "comprobante": "Opcional: sube una captura, foto o archivo del pago.",
            "fecha": "Día en que realizaste la compra.",
            "fecha_pago": "Obligatoria si el método de pago es crédito. Se usa para proyectar tus compromisos futuros.",
            "numero_cuotas_credito": "La fecha máxima de pago corresponde a la primera cuota; las siguientes se programan mensualmente.",
        }
        widgets = {
            "fecha": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "fecha_pago": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "monto": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "comprobante": forms.ClearableFileInput(attrs={"accept": "image/*,.pdf"}),
            "etiquetas": EtiquetaSelectMultiple(attrs={"size": "1", "data-compact-multiple": "true"}),
            "metodo_pago": MetodoPagoSelect(),
            "numero_cuotas_credito": forms.NumberInput(attrs={"min": "1"}),
        }

    def __init__(self, *args, user=None, tipo=None, **kwargs):
        self.tipo = tipo
        super().__init__(*args, user=user, **kwargs)
        self.fields["categoria"].queryset = Categoria.objects.filter(
            usuario=user,
            tipo__in=FINANCIAL_CATEGORY_TYPES,
        ).select_related("parent").order_by("parent__nombre", "nombre")
        self.fields["categoria"].label_from_instance = lambda obj: (
            f"{obj.parent.nombre} > {obj.nombre}" if obj.parent_id else obj.nombre
        )
        self.fields["categoria"].empty_label = "Selecciona una categoría"
        self.fields["categoria"].help_text = "El color de la categoría se utilizará en las gráficas."
        self.fields["categoria"].required = True
        self.fields["cuenta"].queryset = CuentaFinanciera.objects.filter(usuario=user, activa=True).order_by("nombre")
        self.fields["cuenta"].required = self.tipo != MovimientoFinanciero.Tipo.GASTO
        if self.tipo == MovimientoFinanciero.Tipo.INGRESO:
            self.fields["cuenta"].label = "Cuenta de destino"
            self.fields["cuenta"].empty_label = "Selecciona dónde entra el dinero"
            self.fields["fecha"].label = "Fecha de ingreso"
            self.fields["fecha"].help_text = "Día en que recibiste el dinero."
        else:
            self.fields["cuenta"].label = "Cuenta de origen"
            self.fields["cuenta"].empty_label = "Selecciona de dónde sale el dinero"
        self.fields["metodo_pago"].queryset = MetodoPago.objects.filter(usuario=user, activo=True).order_by("nombre")
        self.fields["metodo_pago"].empty_label = "Sin método"
        self.fields["acreedor_credito"].queryset = Acreedor.objects.filter(usuario=user, activo=True).order_by("nombre")
        self.fields["acreedor_credito"].empty_label = "Selecciona un acreedor"
        self.fields["etiquetas"].queryset = Etiqueta.objects.filter(usuario=user).order_by("nombre")
        self.fields["etiquetas"].label = "Etiquetas"
        if self.tipo != MovimientoFinanciero.Tipo.GASTO and not self.instance.pk:
            self.fields.pop("fecha_pago", None)
            self.fields.pop("acreedor_credito", None)
            self.fields.pop("nuevo_acreedor_credito", None)
            self.fields.pop("numero_cuotas_credito", None)
        if not self.instance.pk:
            self.fields.pop("tipo", None)
        else:
            deuda_origen = getattr(self.instance, "deuda_generada", None)
            if deuda_origen and deuda_origen.pagos.filter(estado=PagoDeuda.Estado.CONFIRMADO).exists():
                self.fields["tipo"].disabled = True
                self.fields["tipo"].help_text = "No puedes cambiar el tipo porque este gasto ya tiene cuotas pagadas."
        if "numero_cuotas_credito" in self.fields:
            self.fields["numero_cuotas_credito"].required = False
        if not self.is_bound and not self.instance.pk:
            self.fields["fecha"].initial = timezone.localdate().isoformat()
            self.fields["cuenta"].initial = get_general_account(user)
        if self.instance.pk:
            self.fields.pop("guardar_como_atajo", None)
            self.fields.pop("nombre_atajo", None)

    def clean_comprobante(self):
        return _validate_uploaded_attachment(
            self.cleaned_data.get("comprobante"),
            allowed_extensions=COMPROBANTE_EXTENSIONS,
            max_bytes=10 * 1024 * 1024,
            allow_pdf=True,
        )

    def clean(self):
        cleaned_data = super().clean()
        tipo_efectivo = cleaned_data.get("tipo") or self.tipo
        categoria = cleaned_data.get("categoria")
        metodo_pago = cleaned_data.get("metodo_pago")
        cuenta = cleaned_data.get("cuenta")
        acreedor_credito = cleaned_data.get("acreedor_credito")
        nuevo_acreedor = (cleaned_data.get("nuevo_acreedor_credito") or "").strip()
        numero_cuotas = cleaned_data.get("numero_cuotas_credito")
        fecha = cleaned_data.get("fecha")
        fecha_pago = cleaned_data.get("fecha_pago")

        if tipo_efectivo == MovimientoFinanciero.Tipo.GASTO and not categoria:
            self.add_error("categoria", "Selecciona una categoría para que el gasto aparezca correctamente en las gráficas.")

        es_credito = tipo_efectivo == MovimientoFinanciero.Tipo.GASTO and metodo_pago and metodo_pago.tipo == MetodoPago.Tipo.CREDITO
        if not es_credito and not cuenta:
            self.add_error(
                "cuenta",
                "Selecciona dónde entra el dinero." if tipo_efectivo == MovimientoFinanciero.Tipo.INGRESO else "Selecciona la cuenta de donde sale el dinero.",
            )
        if tipo_efectivo == MovimientoFinanciero.Tipo.GASTO and es_credito and not fecha_pago:
            self.add_error("fecha_pago", "Indica la fecha máxima de pago de la tarjeta.")
        if tipo_efectivo == MovimientoFinanciero.Tipo.GASTO and es_credito:
            if acreedor_credito and nuevo_acreedor:
                self.add_error("nuevo_acreedor_credito", "Selecciona un acreedor o crea uno nuevo, no ambos.")
            elif not acreedor_credito and not nuevo_acreedor:
                self.add_error("acreedor_credito", "Selecciona un acreedor o escribe uno nuevo para la compra a crédito.")
            if not numero_cuotas or numero_cuotas < 1:
                self.add_error("numero_cuotas_credito", "Indica al menos una cuota.")
        if tipo_efectivo == MovimientoFinanciero.Tipo.GASTO and es_credito and fecha and fecha_pago and fecha_pago < fecha:
            self.add_error("fecha_pago", "La fecha máxima de pago no puede ser anterior a la fecha de compra.")
        if not es_credito:
            if "fecha_pago" in self.fields:
                cleaned_data["fecha_pago"] = None
            if "acreedor_credito" in self.fields:
                cleaned_data["acreedor_credito"] = None
            if "nuevo_acreedor_credito" in self.fields:
                cleaned_data["nuevo_acreedor_credito"] = ""
            if "numero_cuotas_credito" in self.fields:
                cleaned_data["numero_cuotas_credito"] = 1
        elif es_credito:
            cleaned_data["cuenta"] = None

        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        tipo_efectivo = self.cleaned_data.get("tipo") or self.tipo
        nombre_nuevo = (self.cleaned_data.get("nuevo_acreedor_credito") or "").strip()
        if nombre_nuevo and tipo_efectivo == MovimientoFinanciero.Tipo.GASTO:
            acreedor = Acreedor.objects.filter(usuario=self.user, nombre__iexact=nombre_nuevo).first()
            if not acreedor:
                acreedor = Acreedor.objects.create(usuario=self.user, nombre=nombre_nuevo)
            instance.acreedor_credito = acreedor
        if instance.categoria_id and not instance.categoria.parent_id:
            instance.categoria = get_general_subcategory(instance.categoria)
        es_credito = (
            tipo_efectivo == MovimientoFinanciero.Tipo.GASTO
            and instance.metodo_pago_id
            and instance.metodo_pago.tipo == MetodoPago.Tipo.CREDITO
        )
        if es_credito:
            instance.cuenta = None
        else:
            instance.fecha_pago = None
            instance.acreedor_credito = None
            instance.numero_cuotas_credito = 1
            if not instance.cuenta_id:
                instance.cuenta = get_general_account(self.user)
        if tipo_efectivo:
            instance.tipo = tipo_efectivo
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class CuentaFinancieraForm(UserScopedModelForm):
    class Meta:
        model = CuentaFinanciera
        fields = ["nombre", "tipo", "saldo_inicial", "color", "activa"]
        widgets = {
            "saldo_inicial": forms.NumberInput(attrs={"step": "0.01"}),
            "color": forms.ColorInput(attrs={"value": "#38bdf8", "title": "Elige un color"}),
        }

    def clean_nombre(self):
        nombre = self.cleaned_data["nombre"]
        if CuentaFinanciera.objects.filter(usuario=self.user, nombre__iexact=nombre).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("Ya existe.")
        return nombre

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, user=user, **kwargs)
        if self.instance.pk:
            self.fields["saldo_inicial"].disabled = True
            self.fields["saldo_inicial"].help_text = "Para cuadrar el saldo usa la accion Conciliar saldo; asi quedara auditado."


class MetodoPagoForm(UserScopedModelForm):
    class Meta:
        model = MetodoPago
        fields = ["nombre", "tipo", "activo"]

    def clean_nombre(self):
        nombre = self.cleaned_data["nombre"]
        if MetodoPago.objects.filter(usuario=self.user, nombre__iexact=nombre).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("Ya existe.")
        return nombre


class EtiquetaForm(UserScopedModelForm):
    class Meta:
        model = Etiqueta
        fields = ["nombre", "color"]
        widgets = {
            "color": forms.ColorInput(attrs={"value": "#6366f1", "title": "Elige un color"}),
        }

    def clean_nombre(self):
        nombre = self.cleaned_data["nombre"]
        if Etiqueta.objects.filter(usuario=self.user, nombre__iexact=nombre).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("Ya existe.")
        return nombre


class AcreedorForm(UserScopedModelForm):
    class Meta:
        model = Acreedor
        fields = ["nombre", "telefono", "email", "nota"]
        labels = {
            "telefono": "Teléfono",
            "email": "Correo electrónico",
            "nota": "Nota opcional",
        }

    def clean_nombre(self):
        nombre = self.cleaned_data["nombre"].strip()
        if Acreedor.objects.filter(
            usuario=self.user,
            nombre__iexact=nombre,
        ).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("Ya existe un acreedor con ese nombre.")
        return nombre


class PresupuestoMensualForm(UserScopedModelForm):
    MONTH_CHOICES = [
        (1, "Enero"),
        (2, "Febrero"),
        (3, "Marzo"),
        (4, "Abril"),
        (5, "Mayo"),
        (6, "Junio"),
        (7, "Julio"),
        (8, "Agosto"),
        (9, "Septiembre"),
        (10, "Octubre"),
        (11, "Noviembre"),
        (12, "Diciembre"),
    ]

    subcategoria = forms.ModelChoiceField(
        queryset=Categoria.objects.none(),
        required=False,
        label="Subcategoría",
        widget=ParentCategorySelect,
    )
    mes = forms.TypedChoiceField(
        choices=MONTH_CHOICES,
        coerce=int,
        label="Mes",
    )

    class Meta:
        model = PresupuestoMensual
        fields = ["categoria", "subcategoria", "anio", "mes", "monto", "nota"]
        labels = {
            "categoria": "Categoría",
        }
        widgets = {
            "monto": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "anio": forms.NumberInput(attrs={"min": "2000"}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, user=user, **kwargs)
        self.fields["categoria"].queryset = Categoria.objects.filter(
            usuario=user,
            tipo__in=FINANCIAL_CATEGORY_TYPES,
            parent__isnull=True,
        ).order_by("nombre")
        self.fields["categoria"].empty_label = "Selecciona una categoría"
        self.fields["subcategoria"].queryset = Categoria.objects.filter(
            usuario=user,
            tipo__in=FINANCIAL_CATEGORY_TYPES,
            parent__isnull=False,
        ).select_related("parent").order_by("parent__nombre", "nombre")
        self.fields["subcategoria"].label_from_instance = lambda obj: f"{obj.parent.nombre} > {obj.nombre}"
        self.fields["subcategoria"].empty_label = "Toda la categoría"

        selected_category = None
        if self.is_bound:
            category_value = self.data.get(self.add_prefix("categoria"))
            if category_value and str(category_value).isdigit():
                selected_category = Categoria.objects.filter(pk=category_value, usuario=user).first()
        elif self.instance.pk and self.instance.categoria_id:
            selected_category = self.instance.categoria.parent or self.instance.categoria
            self.fields["categoria"].initial = selected_category
            if self.instance.categoria.parent_id:
                self.fields["subcategoria"].initial = self.instance.categoria

        if not self.is_bound and not self.instance.pk:
            hoy = timezone.localdate()
            self.fields["anio"].initial = hoy.year
            self.fields["mes"].initial = hoy.month

    def clean(self):
        cleaned_data = super().clean()
        categoria = cleaned_data.get("categoria")
        subcategoria = cleaned_data.get("subcategoria")
        anio = cleaned_data.get("anio")
        mes = cleaned_data.get("mes")
        if mes and not 1 <= mes <= 12:
            self.add_error("mes", "Debe estar entre 1 y 12.")
        if subcategoria and categoria and subcategoria.parent_id != categoria.pk:
            self.add_error("subcategoria", "La subcategoría debe pertenecer a la categoría seleccionada.")

        target_categoria = subcategoria or categoria
        cleaned_data["categoria"] = target_categoria
        if target_categoria and anio and mes:
            period_budgets = PresupuestoMensual.objects.filter(
                usuario=self.user,
                anio=anio,
                mes=mes,
            ).exclude(pk=self.instance.pk)
            if period_budgets.filter(categoria=target_categoria).exists():
                self.add_error("categoria", "Ya existe presupuesto para esa categoría o subcategoría en ese mes.")
            elif target_categoria.parent_id and period_budgets.filter(categoria=target_categoria.parent).exists():
                self.add_error(
                    "subcategoria",
                    "Ya existe un presupuesto para toda esta categoría. Edítalo o elimínalo antes de crear uno por subcategoría.",
                )
            elif not target_categoria.parent_id and period_budgets.filter(categoria__parent=target_categoria).exists():
                self.add_error(
                    "categoria",
                    "Ya existen presupuestos para subcategorías de esta categoría. Edítalos o elimínalos antes de presupuestar el total.",
                )
        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        subcategoria = self.cleaned_data.get("subcategoria")
        if subcategoria:
            instance.categoria = subcategoria
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class MovimientoRecurrenteForm(UserScopedModelForm):
    class Meta:
        model = MovimientoRecurrente
        fields = ["tipo", "categoria", "cuenta", "metodo_pago", "acreedor_credito", "dia_pago_credito", "pago_mes_siguiente", "concepto", "monto", "dia_mes", "aplicar_automaticamente", "activo", "nota"]
        labels = {
            "categoria": "Categoría",
            "metodo_pago": "Método de pago",
            "dia_mes": "Día del mes",
            "cuenta": "Cuenta prevista",
            "aplicar_automaticamente": "Confirmar automáticamente",
            "acreedor_credito": "Acreedor de la tarjeta",
            "dia_pago_credito": "Día máximo de pago de la tarjeta",
            "pago_mes_siguiente": "Pagar en el mes siguiente a la compra",
        }
        help_texts = {
            "cuenta": "Se propondrá al confirmar. Si activas la aplicación automática, esta cuenta se usará directamente.",
            "aplicar_automaticamente": "Al usar tarjeta se crea la cuota sin afectar la cuenta; para otros métodos se usa la cuenta prevista.",
            "dia_pago_credito": "Si el día de pago ya pasó al generarse la compra, la cuota vence el mes siguiente.",
            "pago_mes_siguiente": "Ejemplo: compra el 4 de octubre y paga el 18 de noviembre.",
        }
        widgets = {
            "monto": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "dia_mes": forms.NumberInput(attrs={"min": "1", "max": "31"}),
            "dia_pago_credito": forms.NumberInput(attrs={"min": "1", "max": "31"}),
            "metodo_pago": MetodoPagoSelect(),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, user=user, **kwargs)
        self.fields["categoria"].queryset = Categoria.objects.filter(
            usuario=user,
            tipo__in=FINANCIAL_CATEGORY_TYPES,
        ).select_related("parent").order_by("parent__nombre", "nombre")
        self.fields["categoria"].label_from_instance = lambda obj: (
            f"{obj.parent.nombre} > {obj.nombre}" if obj.parent_id else obj.nombre
        )
        self.fields["categoria"].empty_label = "Sin categoría"
        self.fields["cuenta"].queryset = CuentaFinanciera.objects.filter(usuario=user, activa=True).order_by("nombre")
        self.fields["cuenta"].empty_label = "Selecciona una cuenta"
        self.fields["metodo_pago"].queryset = MetodoPago.objects.filter(usuario=user, activo=True).order_by("nombre")
        self.fields["metodo_pago"].empty_label = "Sin método"
        self.fields["acreedor_credito"].queryset = Acreedor.objects.filter(usuario=user, activo=True).order_by("nombre")
        self.fields["acreedor_credito"].empty_label = "Selecciona un acreedor"
        if not self.is_bound and not self.instance.pk:
            self.fields["cuenta"].initial = get_general_account(user)

    def clean_dia_mes(self):
        dia = self.cleaned_data["dia_mes"]
        if not 1 <= dia <= 31:
            raise forms.ValidationError("Debe estar entre 1 y 31.")
        return dia

    def clean(self):
        cleaned_data = super().clean()
        metodo = cleaned_data.get("metodo_pago")
        es_credito = (
            cleaned_data.get("tipo") == MovimientoFinanciero.Tipo.GASTO
            and metodo and metodo.tipo == MetodoPago.Tipo.CREDITO
        )
        if es_credito:
            if not cleaned_data.get("acreedor_credito"):
                self.add_error("acreedor_credito", "Selecciona el acreedor de la tarjeta.")
            dia_pago = cleaned_data.get("dia_pago_credito")
            if dia_pago is None or not 1 <= dia_pago <= 31:
                self.add_error("dia_pago_credito", "Indica un día entre 1 y 31.")
            cleaned_data["cuenta"] = None
        else:
            cleaned_data["acreedor_credito"] = None
            cleaned_data["dia_pago_credito"] = None
            cleaned_data["pago_mes_siguiente"] = False
        if cleaned_data.get("aplicar_automaticamente") and not es_credito and not cleaned_data.get("cuenta"):
            self.add_error("cuenta", "Selecciona la cuenta que se afectará automáticamente.")
        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        if instance.categoria_id and not instance.categoria.parent_id:
            instance.categoria = get_general_subcategory(instance.categoria)
        if instance.acreedor_credito_id:
            instance.cuenta = None
        elif not instance.cuenta_id:
            instance.cuenta = get_general_account(self.user)
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class PlantillaMovimientoForm(UserScopedModelForm):
    class Meta:
        model = PlantillaMovimiento
        fields = ["nombre", "tipo", "categoria", "cuenta", "metodo_pago", "etiquetas", "concepto", "monto", "nota", "activo"]
        labels = {
            "nombre": "Nombre del atajo",
            "tipo": "Tipo",
            "categoria": "Categoría",
            "cuenta": "Cuenta",
            "metodo_pago": "Método de pago",
            "etiquetas": "Etiquetas",
            "concepto": "Descripción por defecto",
            "monto": "Monto sugerido (opcional)",
            "nota": "Nota",
            "activo": "Activo",
        }
        widgets = {
            "monto": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "etiquetas": EtiquetaSelectMultiple(attrs={"size": "1", "data-compact-multiple": "true"}),
            "nota": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, user=user, **kwargs)
        self.fields["categoria"].queryset = Categoria.objects.filter(
            usuario=user,
            tipo__in=FINANCIAL_CATEGORY_TYPES,
        ).select_related("parent").order_by("parent__nombre", "nombre")
        self.fields["categoria"].label_from_instance = lambda obj: (
            f"{obj.parent.nombre} > {obj.nombre}" if obj.parent_id else obj.nombre
        )
        self.fields["categoria"].empty_label = "Selecciona una categoría"
        self.fields["cuenta"].queryset = CuentaFinanciera.objects.filter(usuario=user, activa=True).order_by("nombre")
        self.fields["cuenta"].empty_label = "Sin cuenta"
        self.fields["metodo_pago"].queryset = MetodoPago.objects.filter(usuario=user, activo=True).order_by("nombre")
        self.fields["metodo_pago"].empty_label = "Sin método"
        self.fields["etiquetas"].queryset = Etiqueta.objects.filter(usuario=user).order_by("nombre")
        self.fields["monto"].required = False


class DeudaForm(UserScopedModelForm):
    acreedor_existente = forms.ModelChoiceField(
        label="Acreedor",
        queryset=Acreedor.objects.none(),
        required=False,
        empty_label="Selecciona un acreedor",
    )
    nuevo_acreedor = forms.CharField(
        label="O crea uno nuevo",
        max_length=120,
        required=False,
        help_text="Se guardara para reutilizarlo en futuras deudas.",
    )

    class Meta:
        model = Deuda
        fields = [
            "acreedor_existente",
            "nuevo_acreedor",
            "categoria",
            "concepto",
            "monto_inicial",
            "capital_original",
            "saldo_actual",
            "tasa_interes_anual",
            "pago_minimo",
            "numero_cuotas",
            "fecha_inicio",
            "fecha_primera_cuota",
            "fecha_vencimiento",
            "estado",
            "nota",
        ]
        widgets = {
            "fecha_inicio": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "fecha_primera_cuota": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "fecha_vencimiento": forms.DateInput(
                format="%Y-%m-%d",
                attrs={
                    "type": "date",
                    "readonly": "readonly",
                    "title": "Se calcula automáticamente según la fecha de inicio y el número de cuotas.",
                },
            ),
            "monto_inicial": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "capital_original": forms.NumberInput(attrs={"step": "0.01", "min": "0", "placeholder": "Opcional, ej. 2000.00"}),
            "saldo_actual": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "numero_cuotas": forms.NumberInput(attrs={"min": "1"}),
            "tasa_interes_anual": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "pago_minimo": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
        }
        labels = {
            "capital_original": "Monto recibido / capital original (opcional)",
            "tasa_interes_anual": "Interés anual (%)",
            "pago_minimo": "Pago mínimo",
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, user=user, **kwargs)
        self.es_registro_simple = not self.instance.pk
        self.fields["acreedor_existente"].queryset = Acreedor.objects.filter(
            usuario=user,
            activo=True,
        ).order_by("nombre")
        if self.instance.pk and self.instance.acreedor_entidad_id:
            self.fields["acreedor_existente"].initial = self.instance.acreedor_entidad
        if self.instance.pk and self.instance.pagos.exists():
            self.fields["saldo_actual"].disabled = True
            self.fields["saldo_actual"].help_text = "El saldo se actualiza al confirmar o eliminar pagos."
        self.fields["categoria"].queryset = Categoria.objects.filter(
            usuario=user,
            tipo__in=FINANCIAL_CATEGORY_TYPES,
        ).select_related("parent").order_by("parent__nombre", "nombre")
        self.fields["categoria"].label_from_instance = lambda obj: (
            f"{obj.parent.nombre} > {obj.nombre}" if obj.parent_id else obj.nombre
        )
        self.fields["categoria"].label = "Categoría"
        self.fields["categoria"].empty_label = "Sin categoría"
        self.fields["capital_original"].help_text = (
            "Si es un avance o préstamo, escribe cuánto recibiste para calcular el interés real."
        )
        if self.es_registro_simple:
            self.fields["numero_cuotas"].label = "Cuotas pendientes de pago"
            self.fields["numero_cuotas"].help_text = "Se generará una cuota pendiente por cada mes."
            self.fields["pago_minimo"].label = "Valor de cada cuota"
            self.fields["pago_minimo"].required = True
            self.fields["pago_minimo"].widget.attrs["min"] = "0.01"
            self.fields["fecha_primera_cuota"].label = "Fecha del próximo pago"
            for nombre in (
                "monto_inicial",
                "saldo_actual",
                "tasa_interes_anual",
                "fecha_inicio",
                "fecha_vencimiento",
            ):
                self.fields[nombre].required = False
                self.fields[nombre].widget = forms.HiddenInput()
        if not self.is_bound and self.es_registro_simple:
            fecha_inicio = timezone.localdate()
            self.fields["fecha_inicio"].initial = fecha_inicio.isoformat()
            self.fields["fecha_primera_cuota"].initial = add_months(fecha_inicio, 1).isoformat()
            self.fields["numero_cuotas"].initial = 1
            self.fields["fecha_vencimiento"].initial = add_months(fecha_inicio, 1).isoformat()

    def clean(self):
        cleaned_data = super().clean()
        acreedor = cleaned_data.get("acreedor_existente")
        nuevo_acreedor = (cleaned_data.get("nuevo_acreedor") or "").strip()
        if acreedor and nuevo_acreedor:
            self.add_error("nuevo_acreedor", "Selecciona un acreedor o crea uno nuevo, no ambos.")
        elif not acreedor and not nuevo_acreedor:
            self.add_error("acreedor_existente", "Selecciona un acreedor o escribe uno nuevo.")
        elif acreedor and acreedor.usuario_id != self.user.id:
            self.add_error("acreedor_existente", "El acreedor seleccionado no es valido.")
        fecha_inicio = cleaned_data.get("fecha_inicio")
        fecha_primera_cuota = cleaned_data.get("fecha_primera_cuota")
        numero_cuotas = cleaned_data.get("numero_cuotas")
        monto_inicial = cleaned_data.get("monto_inicial")
        capital_original = cleaned_data.get("capital_original")
        saldo_actual = cleaned_data.get("saldo_actual")
        tasa_interes = cleaned_data.get("tasa_interes_anual")
        pago_minimo = cleaned_data.get("pago_minimo")

        if capital_original is not None and capital_original <= 0:
            self.add_error("capital_original", "El monto recibido debe ser mayor que cero.")

        if self.es_registro_simple:
            if pago_minimo is not None and pago_minimo <= 0:
                self.add_error("pago_minimo", "El valor de cada cuota debe ser mayor que cero.")
            if numero_cuotas and pago_minimo is not None and pago_minimo > 0:
                total_pendiente = pago_minimo * Decimal(numero_cuotas)
                cleaned_data["monto_inicial"] = total_pendiente
                cleaned_data["saldo_actual"] = total_pendiente
                cleaned_data["fecha_inicio"] = timezone.localdate()
                cleaned_data["tasa_interes_anual"] = None
                if capital_original is not None and capital_original > 0:
                    if capital_original > total_pendiente:
                        self.add_error("capital_original", "El monto recibido no puede superar el total a pagar.")
                    else:
                        from .services import calcular_interes_implicito_deuda

                        implicito = calcular_interes_implicito_deuda(
                            capital_original,
                            total_pendiente,
                            numero_cuotas,
                        )
                        if implicito is not None:
                            cleaned_data["tasa_interes_anual"] = implicito["tasa_anual_nominal"]
                monto_inicial = total_pendiente
                saldo_actual = total_pendiente
                fecha_inicio = cleaned_data["fecha_inicio"]
        else:
            if monto_inicial is not None and monto_inicial <= 0:
                self.add_error("monto_inicial", "El monto inicial debe ser mayor que cero.")
            if saldo_actual is not None and saldo_actual < 0:
                self.add_error("saldo_actual", "El saldo actual no puede ser negativo.")
            if monto_inicial is not None and saldo_actual is not None and saldo_actual > monto_inicial:
                self.add_error("saldo_actual", "El saldo actual no puede superar el monto inicial.")
            if tasa_interes is not None and tasa_interes < 0:
                self.add_error("tasa_interes_anual", "La tasa no puede ser negativa.")
            if pago_minimo is not None and pago_minimo < 0:
                self.add_error("pago_minimo", "El pago mínimo no puede ser negativo.")
            if saldo_actual is not None and pago_minimo is not None and pago_minimo > saldo_actual:
                self.add_error("pago_minimo", "El pago mínimo no puede superar el saldo actual.")
            if (
                capital_original is not None
                and capital_original > 0
                and monto_inicial is not None
                and numero_cuotas
            ):
                if capital_original > monto_inicial:
                    self.add_error("capital_original", "El monto recibido no puede superar el monto inicial total.")
                elif tasa_interes is None or tasa_interes == 0:
                    from .services import calcular_interes_implicito_deuda

                    implicito = calcular_interes_implicito_deuda(
                        capital_original,
                        monto_inicial,
                        numero_cuotas,
                    )
                    if implicito is not None:
                        cleaned_data["tasa_interes_anual"] = implicito["tasa_anual_nominal"]

        if fecha_inicio and fecha_primera_cuota and fecha_primera_cuota < fecha_inicio:
            self.add_error("fecha_primera_cuota", "La primera cuota no puede ser anterior al inicio de la deuda.")
        if fecha_primera_cuota and numero_cuotas:
            cleaned_data["fecha_vencimiento"] = add_months(fecha_primera_cuota, numero_cuotas - 1)

        if self.instance.pk and numero_cuotas:
            if numero_cuotas < self.instance.cuotas_pagadas_previas:
                self.add_error(
                    "numero_cuotas",
                    f"No puede ser menor que las cuotas pagadas previamente ({self.instance.cuotas_pagadas_previas}).",
                )
            ultima_cuota_confirmada = self.instance.pagos.filter(
                estado=PagoDeuda.Estado.CONFIRMADO,
                cuota_numero__isnull=False,
            ).order_by("-cuota_numero").values_list("cuota_numero", flat=True).first()
            if ultima_cuota_confirmada and numero_cuotas < ultima_cuota_confirmada:
                self.add_error(
                    "numero_cuotas",
                    f"No puede ser menor que la última cuota pagada ({ultima_cuota_confirmada}).",
                )

        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        acreedor = self.cleaned_data.get("acreedor_existente")
        nombre_nuevo = (self.cleaned_data.get("nuevo_acreedor") or "").strip()
        if nombre_nuevo:
            acreedor = Acreedor.objects.filter(
                usuario=self.user,
                nombre__iexact=nombre_nuevo,
            ).first()
            if not acreedor:
                acreedor = Acreedor.objects.create(usuario=self.user, nombre=nombre_nuevo)
        instance.acreedor_entidad = acreedor
        instance.acreedor = acreedor.nombre
        if instance.categoria_id and not instance.categoria.parent_id:
            instance.categoria = get_general_subcategory(instance.categoria)
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class AjusteSaldoForm(forms.Form):
    saldo_nuevo = FlexibleDecimalField(
        label="Saldo real",
        max_digits=12,
        decimal_places=2,
        widget=forms.TextInput(attrs={"class": "form-control", "inputmode": "decimal", "data-decimal-input": ""}),
    )
    motivo = forms.CharField(
        label="Motivo del ajuste",
        min_length=5,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 3, "placeholder": "Ej.: conciliacion con estado bancario"}),
    )

    def __init__(self, *args, saldo_actual=None, **kwargs):
        self.saldo_actual = saldo_actual
        super().__init__(*args, **kwargs)

    def clean_saldo_nuevo(self):
        saldo_nuevo = self.cleaned_data["saldo_nuevo"]
        if self.saldo_actual is not None and saldo_nuevo == self.saldo_actual:
            raise forms.ValidationError("El saldo real ya coincide con el saldo calculado.")
        return saldo_nuevo


class ImportacionBancariaForm(forms.ModelForm):
    archivo = forms.FileField(
        label="Estado de cuenta CSV",
        help_text="Hasta 2 MB. Debe contener fecha, descripción y monto; también acepta débito/crédito.",
        widget=forms.FileInput(attrs={"accept": ".csv,text/csv"}),
    )

    class Meta:
        model = ImportacionBancaria
        fields = ["cuenta"]

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["cuenta"].queryset = CuentaFinanciera.objects.filter(usuario=user, activa=True).order_by("nombre")
        self.fields["cuenta"].empty_label = "Selecciona la cuenta del archivo"
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-select" if isinstance(field.widget, forms.Select) else "form-control"

    def clean_archivo(self):
        uploaded = self.cleaned_data["archivo"]
        if uploaded.size > 2 * 1024 * 1024:
            raise forms.ValidationError("El archivo supera el límite de 2 MB.")
        if not uploaded.name.lower().endswith(".csv"):
            raise forms.ValidationError("Selecciona un archivo CSV.")
        return uploaded


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("widget", MultipleFileInput())
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        single_file_clean = super().clean
        if isinstance(data, (list, tuple)):
            return [single_file_clean(d, initial) for d in data if d]
        return [single_file_clean(data, initial)] if data else []


class ConciliacionTarjetaForm(forms.Form):
    acreedor = forms.ModelChoiceField(queryset=Acreedor.objects.none(), label="Tarjeta o acreedor")
    mes = forms.DateField(
        label="Mes del total escrito", required=False,
        input_formats=["%Y-%m"],
        widget=forms.DateInput(attrs={"type": "month", "class": "form-control"}, format="%Y-%m"),
    )
    archivo = MultipleFileField(
        label="Capturas de movimientos o estado PDF",
        required=False,
        help_text="Sube 1 o varias capturas de tu app bancaria (JPG, PNG, WebP) o el estado en PDF. Máximo 10 MB por archivo.",
        widget=MultipleFileInput(attrs={"accept": ".pdf,.jpg,.jpeg,.png,.webp,application/pdf,image/*", "class": "form-control"}),
    )
    monto_total = forms.DecimalField(
        label="O escribe el total a conciliar (USD)", required=False, min_value=Decimal("0.01"),
        max_digits=12, decimal_places=2,
        widget=forms.NumberInput(attrs={"step": "0.01", "min": "0.01", "class": "form-control"}),
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["acreedor"].queryset = Acreedor.objects.filter(usuario=user, activo=True).order_by("nombre")
        self.fields["acreedor"].widget.attrs["class"] = "form-select"

    def clean_mes(self):
        month = self.cleaned_data["mes"]
        return month.replace(day=1) if month else None

    def clean(self):
        data = super().clean()
        uploaded, amount = data.get("archivo"), data.get("monto_total")
        files = uploaded if isinstance(uploaded, list) else ([uploaded] if uploaded else [])
        if not files and self.files:
            files = self.files.getlist("archivo")
        data["archivos"] = files
        if files and amount is not None:
            self.add_error("monto_total", "Sube un archivo o escribe un total, no ambos.")
        elif amount is not None:
            data["tipo_entrada"] = "total_monto"
            if not data.get("mes"):
                self.add_error("mes", "Selecciona el mes del total escrito.")
        elif files:
            if len(files) > 20:
                self.add_error("archivo", "Puedes subir máximo 20 imágenes a la vez.")
            has_pdf = any(f.name.lower().endswith(".pdf") for f in files)
            if has_pdf and len(files) > 1:
                self.add_error("archivo", "Si subes un PDF, selecciona solo ese archivo.")
            for f in files:
                name = f.name.lower()
                if f.size > 10 * 1024 * 1024:
                    self.add_error("archivo", "Cada archivo debe pesar como máximo 10 MB.")
                    break
                if not (name.endswith(".pdf") or name.endswith((".jpg", ".jpeg", ".png", ".webp"))):
                    self.add_error("archivo", "Selecciona un PDF o imágenes JPG, PNG o WebP.")
                    break
            data["tipo_entrada"] = "pdf" if has_pdf else "imagen"
            data["mes"] = None
        elif not self.errors:
            self.add_error("archivo", "Sube capturas o un PDF, o escribe el total.")
        return data


class ImportacionAmortizacionForm(forms.Form):
    archivo = forms.FileField(
        label="Archivo o imagen con las cuotas",
        help_text=(
            "PDF, JPG, PNG o WebP de hasta 10 MB. Las imágenes y los formatos de PDF no reconocidos "
            "se leen con la IA configurada. Nada se guarda sin tu confirmación."
        ),
        widget=forms.FileInput(
            attrs={"accept": "application/pdf,image/jpeg,image/png,image/webp,.pdf,.jpg,.jpeg,.png,.webp", "class": "form-control"}
        ),
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.setdefault(
                "class",
                "form-select" if isinstance(field.widget, forms.Select) else "form-control",
            )

    def clean_archivo(self):
        uploaded = self.cleaned_data["archivo"]
        if uploaded.size > 10 * 1024 * 1024:
            raise forms.ValidationError("El archivo supera el límite de 10 MB.")
        if not uploaded.name.lower().endswith((".pdf", ".jpg", ".jpeg", ".png", ".webp")):
            raise forms.ValidationError("Selecciona un PDF o una imagen JPG, PNG o WebP.")
        return uploaded


class ConfirmarImportacionAmortizacionForm(forms.Form):
    acreedor = forms.ModelChoiceField(
        label="Acreedor",
        queryset=Acreedor.objects.none(),
        empty_label="Selecciona un acreedor",
        help_text="Obligatorio. Si no existe, créalo con el botón + Nuevo acreedor.",
    )
    categoria = forms.ModelChoiceField(
        label="Categoría",
        queryset=Categoria.objects.none(),
        empty_label="Selecciona una categoría",
        help_text="Obligatoria para clasificar la deuda.",
    )
    etiquetas = forms.ModelMultipleChoiceField(
        label="Etiquetas",
        queryset=Etiqueta.objects.none(),
        required=False,
        widget=EtiquetaSelectMultiple(attrs={"size": "1", "data-compact-multiple": "true"}),
        help_text="Opcionales. Puedes crear y seleccionar varias.",
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["acreedor"].queryset = Acreedor.objects.filter(usuario=user, activo=True).order_by("nombre")
        self.fields["categoria"].queryset = Categoria.objects.filter(
            usuario=user,
            tipo__in=FINANCIAL_CATEGORY_TYPES,
        ).select_related("parent").order_by("parent__nombre", "nombre")
        self.fields["categoria"].label_from_instance = lambda obj: (
            f"{obj.parent.nombre} > {obj.nombre}" if obj.parent_id else obj.nombre
        )
        self.fields["etiquetas"].queryset = Etiqueta.objects.filter(usuario=user).order_by("nombre")
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-select" if isinstance(field.widget, forms.Select) else "form-control"


class CapturaComprobanteForm(forms.ModelForm):
    class Meta:
        model = CapturaComprobante
        fields = ["archivo"]
        labels = {"archivo": "Imagen del comprobante"}
        help_texts = {"archivo": "Puedes tomar una foto o elegir una imagen guardada en Galería, Fotos o Descargas. Máximo 5 MB."}
        widgets = {
            "archivo": forms.FileInput(
                attrs={
                    "accept": "image/*,.jpg,.jpeg,.png,.webp",
                    "class": "receipt-file-input",
                    "data-receipt-file": "",
                }
            )
        }

    def clean_archivo(self):
        uploaded = self.cleaned_data["archivo"]
        if uploaded.size > 5 * 1024 * 1024:
            raise forms.ValidationError("La imagen supera el límite de 5 MB.")
        return uploaded


class RevisionComprobanteForm(forms.Form):
    tipo = forms.ChoiceField(label="Tipo", choices=MovimientoFinanciero.Tipo.choices)
    monto = FlexibleDecimalField(
        label="Monto",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.01"),
        widget=forms.TextInput(attrs={"inputmode": "decimal", "data-decimal-input": ""}),
    )
    concepto = forms.CharField(label="Concepto", max_length=160)
    fecha = forms.DateField(label="Fecha", widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))
    categoria = forms.ModelChoiceField(queryset=Categoria.objects.none(), label="Categoría")
    etiquetas = forms.ModelMultipleChoiceField(
        queryset=Etiqueta.objects.none(),
        label="Etiquetas",
        required=False,
        widget=EtiquetaSelectMultiple(attrs={"size": "1", "data-compact-multiple": "true"}),
    )
    metodo_pago = forms.ModelChoiceField(
        queryset=MetodoPago.objects.none(),
        label="Método de pago",
        required=False,
        widget=MetodoPagoSelect(),
    )
    cuenta = forms.ModelChoiceField(queryset=CuentaFinanciera.objects.none(), label="Cuenta", required=False)
    acreedor_credito = forms.ModelChoiceField(
        queryset=Acreedor.objects.none(),
        label="Acreedor",
        required=False,
    )
    numero_cuotas_credito = forms.IntegerField(
        label="Número de cuotas",
        min_value=1,
        initial=1,
        required=False,
        widget=forms.NumberInput(attrs={"min": "1"}),
    )
    fecha_pago = forms.DateField(
        label="Fecha máxima de pago de la primera cuota",
        required=False,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        help_text="Las cuotas siguientes se programarán mensualmente desde esta fecha.",
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["categoria"].queryset = Categoria.objects.filter(
            usuario=user, tipo=Categoria.Tipo.FINANZAS, parent__isnull=False
        ).select_related("parent").order_by("parent__nombre", "nombre")
        self.fields["categoria"].label_from_instance = lambda obj: f"{obj.parent.nombre} > {obj.nombre}"
        self.fields["etiquetas"].queryset = Etiqueta.objects.filter(usuario=user).order_by("nombre")
        self.fields["cuenta"].queryset = CuentaFinanciera.objects.filter(usuario=user, activa=True).order_by("nombre")
        self.fields["metodo_pago"].queryset = MetodoPago.objects.filter(usuario=user, activo=True).order_by("nombre")
        self.fields["acreedor_credito"].queryset = Acreedor.objects.filter(usuario=user, activo=True).order_by("nombre")
        self.fields["acreedor_credito"].empty_label = "Selecciona un acreedor"
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-select" if isinstance(field.widget, forms.Select) else "form-control"

    def clean(self):
        cleaned_data = super().clean()
        tipo = cleaned_data.get("tipo")
        metodo_pago = cleaned_data.get("metodo_pago")
        cuenta = cleaned_data.get("cuenta")
        acreedor = cleaned_data.get("acreedor_credito")
        numero_cuotas = cleaned_data.get("numero_cuotas_credito")
        fecha = cleaned_data.get("fecha")
        fecha_pago = cleaned_data.get("fecha_pago")
        es_credito = (
            tipo == MovimientoFinanciero.Tipo.GASTO
            and metodo_pago
            and metodo_pago.tipo == MetodoPago.Tipo.CREDITO
        )

        if es_credito:
            if not acreedor:
                self.add_error("acreedor_credito", "Selecciona uno de los acreedores disponibles para la compra a crédito.")
            if not numero_cuotas:
                self.add_error("numero_cuotas_credito", "Indica al menos una cuota.")
            if not fecha_pago:
                self.add_error("fecha_pago", "Indica la fecha máxima de pago de la primera cuota.")
            elif fecha and fecha_pago < fecha:
                self.add_error("fecha_pago", "La fecha máxima de pago no puede ser anterior a la fecha de compra.")
            cleaned_data["cuenta"] = None
        else:
            if not cuenta:
                self.add_error("cuenta", "Selecciona la cuenta donde ocurrió el movimiento.")
            cleaned_data["acreedor_credito"] = None
            cleaned_data["numero_cuotas_credito"] = 1
            cleaned_data["fecha_pago"] = None

        return cleaned_data


class TransferenciaCuentaForm(UserScopedModelForm):
    class Meta:
        model = TransferenciaCuenta
        fields = ["cuenta_origen", "cuenta_destino", "monto", "fecha", "nota"]
        labels = {
            "cuenta_origen": "Desde",
            "cuenta_destino": "Hacia",
        }
        widgets = {
            "monto": forms.NumberInput(attrs={"step": "0.01", "min": "0.01"}),
            "fecha": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, user=user, **kwargs)
        cuentas = CuentaFinanciera.objects.filter(usuario=user, activa=True).order_by("nombre")
        self.fields["cuenta_origen"].queryset = cuentas
        self.fields["cuenta_destino"].queryset = cuentas
        self.fields["cuenta_origen"].empty_label = "Selecciona la cuenta de origen"
        self.fields["cuenta_destino"].empty_label = "Selecciona la cuenta de destino"
        self.fields["cuenta_origen"].help_text = "Mostraremos el saldo disponible antes de continuar."
        self.fields["monto"].help_text = "No puede superar el saldo disponible en la cuenta de origen."
        self.fields["nota"].widget.attrs.update({"rows": 3, "placeholder": "Ej.: dinero para gastos semanales (opcional)"})
        if not self.is_bound:
            self.fields["fecha"].initial = timezone.localdate().isoformat()

    def clean(self):
        cleaned_data = super().clean()
        origen = cleaned_data.get("cuenta_origen")
        destino = cleaned_data.get("cuenta_destino")
        monto = cleaned_data.get("monto")
        if origen and destino and origen == destino:
            self.add_error("cuenta_destino", "La cuenta de destino debe ser diferente.")
        if monto is not None and monto <= 0:
            self.add_error("monto", "El monto debe ser mayor que cero.")
        return cleaned_data


class PagoDeudaForm(UserScopedModelForm):
    class Meta:
        model = PagoDeuda
        fields = ["cuenta", "monto", "fecha", "nota"]
        labels = {"cuenta": "Cuenta de pago"}
        widgets = {
            "fecha": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "monto": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, user=user, **kwargs)
        self.fields["cuenta"].queryset = CuentaFinanciera.objects.filter(usuario=user, activa=True).order_by("nombre")
        self.fields["cuenta"].empty_label = "Selecciona de dónde sale el dinero"
        self.fields["cuenta"].required = True
        if not self.is_bound and not self.instance.pk:
            self.fields["fecha"].initial = timezone.localdate().isoformat()

    def clean_monto(self):
        monto = self.cleaned_data["monto"]
        if monto <= 0:
            raise forms.ValidationError("El monto debe ser mayor que cero.")
        return monto


class ConfirmarPagoDeudaForm(BootstrapFormMixin, forms.Form):
    cuenta = forms.ModelChoiceField(
        label="Cuenta de pago",
        queryset=CuentaFinanciera.objects.none(),
        empty_label="Selecciona de dónde sale el dinero",
    )

    def __init__(self, *args, user=None, saldos=None, **kwargs):
        super().__init__(*args, **kwargs)
        saldos = saldos or {}
        self.fields["cuenta"].queryset = CuentaFinanciera.objects.filter(
            usuario=user,
            activa=True,
        ).order_by("nombre")
        self.fields["cuenta"].label_from_instance = lambda cuenta: (
            f"{cuenta.nombre} · disponible {saldos.get(cuenta.pk, Decimal('0')):.2f}"
        )
        self.apply_bootstrap_classes()


class PagoAgrupadoDeudaForm(ConfirmarPagoDeudaForm):
    monto = forms.DecimalField(
        label="Monto a pagar",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.01"),
        required=False,
        widget=forms.NumberInput(attrs={"min": "0.01", "step": "0.01"}),
        help_text="Déjalo vacío para pagar todas las cuotas seleccionadas.",
    )


class ConfirmarMovimientoForm(BootstrapFormMixin, forms.Form):
    cuenta = forms.ModelChoiceField(
        label="Cuenta",
        queryset=CuentaFinanciera.objects.none(),
    )

    def __init__(self, *args, user=None, movimiento=None, saldos=None, **kwargs):
        super().__init__(*args, **kwargs)
        if (
            movimiento
            and movimiento.tipo == MovimientoFinanciero.Tipo.GASTO
            and movimiento.metodo_pago_id
            and movimiento.metodo_pago.tipo == MetodoPago.Tipo.CREDITO
            and movimiento.acreedor_credito_id
            and movimiento.fecha_pago
        ):
            self.fields.pop("cuenta")
            return
        saldos = saldos or {}
        es_ingreso = movimiento and movimiento.tipo == MovimientoFinanciero.Tipo.INGRESO
        self.fields["cuenta"].label = "Cuenta de destino" if es_ingreso else "Cuenta de origen"
        self.fields["cuenta"].empty_label = (
            "Selecciona dónde entra el dinero" if es_ingreso else "Selecciona de dónde sale el dinero"
        )
        self.fields["cuenta"].queryset = CuentaFinanciera.objects.filter(
            usuario=user,
            activa=True,
        ).order_by("nombre")
        self.fields["cuenta"].label_from_instance = lambda cuenta: (
            f"{cuenta.nombre} · saldo {saldos.get(cuenta.pk, Decimal('0')):.2f}"
        )
        if movimiento:
            cuenta_sugerida_id = movimiento.cuenta_id
            if not cuenta_sugerida_id and movimiento.recurrente_id:
                cuenta_sugerida_id = movimiento.recurrente.cuenta_id
            if cuenta_sugerida_id:
                self.fields["cuenta"].initial = cuenta_sugerida_id
        self.apply_bootstrap_classes()
