from django.db import models
from django.contrib.auth.models import User


class StaffProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, verbose_name="Usuario")
    position = models.CharField(max_length=100, verbose_name="Cargo")
    department = models.CharField(max_length=100, verbose_name="Departamento")
    phone = models.CharField(max_length=20, verbose_name="Teléfono")
    can_verify_payments = models.BooleanField(default=False, verbose_name="Puede Verificar Pagos")
    can_manage_reservations = models.BooleanField(default=False, verbose_name="Puede Gestionar Reservas")
    can_view_reports = models.BooleanField(default=False, verbose_name="Puede Ver Reportes")

    class Meta:
        verbose_name = "Perfil de Staff"
        verbose_name_plural = "Perfiles de Staff"

    def __str__(self):
        return f"{self.user.get_full_name()} - {self.position}"


class AuditLog(models.Model):
    """Modelo para registrar todas las acciones importantes del sistema"""
    ACTION_CHOICES = [
        ('login', 'Inicio de Sesión'),
        ('logout', 'Cierre de Sesión'),
        ('verify_payment', 'Pago Verificado'),
        ('reject_payment', 'Pago Rechazado'),
        ('update_status', 'Estado de Reservación Actualizado'),
        ('delete_reservation', 'Reservación Eliminada'),
        ('create_user', 'Usuario Creado'),
        ('edit_user', 'Usuario Editado'),
        ('delete_user', 'Usuario Eliminado'),
        ('room_update', 'Habitación Actualizada'),
        ('backup_created', 'Respaldo Creado'),
        ('backup_auto', 'Respaldo Automático Creado'),
        ('backup_uploaded', 'Respaldo Importado'),
        ('backup_restored', 'Respaldo Restaurado'),
        ('backup_deleted', 'Respaldo Eliminado'),
        ('backup_schedule_updated', 'Programación de Respaldos Actualizada'),
        ('service_verify', 'Pago de Servicio Verificado'),
        ('service_reject', 'Pago de Servicio Rechazado'),
        ('service_status', 'Estado de Servicio Actualizado'),
        ('service_delete', 'Reserva de Servicio Eliminada'),
        ('event_created', 'Consulta de Evento Registrada'),
        ('event_deleted', 'Consulta de Evento Eliminada'),
        ('event_read', 'Consulta de Evento Marcada'),
    ]

    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="Usuario")
    action = models.CharField(max_length=50, choices=ACTION_CHOICES, verbose_name="Acción")
    description = models.TextField(verbose_name="Descripción")
    ip_address = models.GenericIPAddressField(null=True, blank=True, verbose_name="Dirección IP")
    timestamp = models.DateTimeField(auto_now_add=True, verbose_name="Fecha y Hora")

    class Meta:
        ordering = ['-timestamp']
        verbose_name = "Registro de Auditoría"
        verbose_name_plural = "Registros de Auditoría"

    def __str__(self):
        return f"{self.user} - {self.get_action_display()} - {self.timestamp.strftime('%d/%m/%Y %H:%M')}"


class BackupSettings(models.Model):
    """Configuración de respaldos automáticos programados"""
    INTERVAL_CHOICES = [
        (30, 'Cada 30 minutos'),
        (60, 'Cada 1 hora'),
        (360, 'Cada 6 horas'),
        (720, 'Cada 12 horas'),
        (1440, 'Cada 24 horas (Diario)'),
        (10080, 'Cada 7 días (Semanal)'),
        (43200, 'Cada 30 días (Mensual)'),
    ]

    is_enabled = models.BooleanField(default=False, verbose_name="Respaldo Automático Activo")
    interval_minutes = models.IntegerField(default=1440, verbose_name="Frecuencia (minutos)")
    last_auto_backup = models.DateTimeField(null=True, blank=True, verbose_name="Último Respaldo Automático")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Última Actualización")

    class Meta:
        verbose_name = "Configuración de Respaldos"
        verbose_name_plural = "Configuración de Respaldos"

    def __str__(self):
        estado = "Activo" if self.is_enabled else "Inactivo"
        return f"Respaldo Automático ({estado} - {self.interval_display})"

    @property
    def interval_display(self):
        choices_dict = dict(self.INTERVAL_CHOICES)
        if self.interval_minutes in choices_dict:
            return choices_dict[self.interval_minutes]
        if self.interval_minutes >= 1440 and self.interval_minutes % 1440 == 0:
            days = self.interval_minutes // 1440
            return f"Cada {days} día{'s' if days != 1 else ''}"
        if self.interval_minutes >= 60 and self.interval_minutes % 60 == 0:
            hours = self.interval_minutes // 60
            return f"Cada {hours} hora{'s' if hours != 1 else ''}"
        return f"Cada {self.interval_minutes} minuto{'s' if self.interval_minutes != 1 else ''}"
