from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User, Group
from django.contrib import messages
from django.http import JsonResponse, FileResponse
from django.db.models import Count, Sum, Q
from reservations.models import Reservation, PaymentProof, Customer, ServiceReservation, ServicePaymentProof, EventInquiry
from core.models import Room
from .models import StaffProfile, AuditLog, BackupSettings
from .backup_scheduler import (
    get_backup_dir,
    is_valid_backup_filename,
    validate_sqlite_file,
    create_sqlite_backup,
    check_and_run_scheduled_backup,
)
from .pdf_reports import build_pdf_report
from django.utils import timezone
from datetime import datetime, date, timedelta
from django.core.mail import EmailMultiAlternatives
from django.conf import settings
from django.template.loader import render_to_string
from django.templatetags.static import static
from email.mime.image import MIMEImage
import os
import shutil
from pathlib import Path

def log_audit(request, action, description):
    """Registrar una acción en el historial de auditoría"""
    ip = (request.META.get('HTTP_X_FORWARDED_FOR') or request.META.get('REMOTE_ADDR', '') or '').strip()
    if ',' in ip:
        ip = ip.split(',')[0].strip()
    AuditLog.objects.create(
        user=request.user if request.user.is_authenticated else None,
        action=action,
        description=description,
        ip_address=ip or None,
    )


def staff_required(view_func):
    """Decorador para verificar que el usuario es staff"""
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        if not (request.user.is_staff or hasattr(request.user, 'staffprofile')):
            messages.error(request, 'No tiene permisos para acceder a esta sección.')
            return redirect('home')
        return view_func(request, *args, **kwargs)
    return wrapper


def _is_recepcionista(user):
    """Retorna True si el usuario es solo recepcionista (solo lectura)"""
    if user.is_superuser:
        return False
    if user.groups.filter(name='Encargados de Reservaciones').exists():
        return False
    if user.groups.filter(name='Recepcionistas de Datos').exists():
        return True
    # Si no tiene grupo, tratar como solo lectura
    return not user.is_superuser


def _is_operador_aqua(user):
    """Retorna True si el usuario es Operador Aqua Spa Gym"""
    if user.is_superuser:
        return False
    return user.groups.filter(name='Operadores Aqua Spa Gym').exists()


def can_edit_required(view_func):
    """Decorador: bloquea a recepcionistas de hacer cambios"""
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        if _is_recepcionista(request.user):
            messages.error(request, 'No tienes permisos para realizar esta acción. Tu rol es solo de lectura.')
            return redirect('staff_dashboard')
        return view_func(request, *args, **kwargs)
    return wrapper


def superuser_required(view_func):
    """Decorador: solo superusuarios o miembros de Super Administradores pueden acceder"""
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        if not (request.user.is_superuser or request.user.groups.filter(name='Super Administradores').exists()):
            messages.error(request, 'Solo el administrador principal puede realizar esta acción.')
            return redirect('staff_dashboard')
        return view_func(request, *args, **kwargs)
    return wrapper


def can_edit_services_required(view_func):
    """Decorador: permite a operadores Aqua y superiores editar servicios"""
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        if _is_recepcionista(request.user):
            messages.error(request, 'No tienes permisos para realizar esta acción.')
            return redirect('staff_dashboard')
        return view_func(request, *args, **kwargs)
    return wrapper


def _get_filtered_reservations(request):
    """Retorna reservaciones de habitaciones filtradas y sus parámetros activos."""
    qs = Reservation.objects.select_related('customer__user', 'room').all().order_by('-created_at')
    status_filter = request.GET.get('status', '')
    service_filter = request.GET.get('service', '')
    if status_filter:
        qs = qs.filter(status=status_filter)
    if service_filter:
        qs = qs.filter(service_type=service_filter)
    return qs, status_filter, service_filter


def _get_filtered_service_reservations(request):
    """Retorna reservaciones de servicios Spa/Gym filtradas y sus parámetros activos."""
    qs = ServiceReservation.objects.select_related('customer__user').all().order_by('-created_at')
    svc_status_filter = request.GET.get('svc_status', '')
    svc_cat_filter = request.GET.get('svc_cat', '')
    if svc_status_filter:
        qs = qs.filter(status=svc_status_filter)
    if svc_cat_filter:
        qs = qs.filter(service_category=svc_cat_filter)
    return qs, svc_status_filter, svc_cat_filter


def _get_filtered_rooms(request):
    """Retorna habitaciones filtradas por piso, canal y tipo."""
    qs = Room.objects.all().order_by('floor', 'room_number')
    floor_filter = request.GET.get('floor', '')
    channel_filter = request.GET.get('channel', '')
    type_filter = request.GET.get('type', '')
    if floor_filter and floor_filter.isdigit():
        qs = qs.filter(floor=int(floor_filter))
    if channel_filter:
        qs = qs.filter(sales_channel=channel_filter)
    if type_filter:
        qs = qs.filter(room_type=type_filter)
    return qs, floor_filter, channel_filter, type_filter


def _get_filtered_audit_logs(request):
    """Retorna registros de auditoría filtrados por acción, usuario y fechas."""
    qs = AuditLog.objects.select_related('user').all()
    action_filter = request.GET.get('action', '')
    user_filter = request.GET.get('user', '')
    date_from = request.GET.get('date_from', '')
    date_to = request.GET.get('date_to', '')

    if action_filter:
        qs = qs.filter(action=action_filter)
    if user_filter == 'system':
        qs = qs.filter(user__isnull=True)
    elif user_filter and user_filter.isdigit():
        qs = qs.filter(user__id=int(user_filter))
    if date_from:
        qs = qs.filter(timestamp__date__gte=date_from)
    if date_to:
        qs = qs.filter(timestamp__date__lte=date_to)
    return qs, action_filter, user_filter, date_from, date_to


@staff_required
def dashboard(request):
    """Dashboard principal del staff"""
    today = date.today()
    mode = request.GET.get('mode', 'rooms')

    # Si es operador Aqua, forzar modo spa_gym
    if _is_operador_aqua(request.user):
        mode = 'spa_gym'

    # Estadísticas generales de HABITACIONES
    total_reservations = Reservation.objects.count()
    pending_reservations = Reservation.objects.filter(status='pending').count()
    payment_uploaded = Reservation.objects.filter(status='payment_uploaded').count()
    confirmed_reservations = Reservation.objects.filter(status='confirmed').count()
    cancelled_reservations = Reservation.objects.filter(status='cancelled').count()
    completed_reservations = Reservation.objects.filter(status='completed').count()

    # Ingresos habitaciones
    total_income = Reservation.objects.filter(
        status__in=['confirmed', 'completed']
    ).aggregate(total=Sum('total_price'))['total'] or 0

    # Habitaciones
    total_rooms = Room.objects.filter(is_active=True).count()
    available_rooms = Room.objects.filter(is_active=True, status='available').count()
    available_web = Room.objects.filter(is_active=True, status='available', sales_channel='web').count()
    available_door = Room.objects.filter(is_active=True, status='available', sales_channel='puerta').count()
    
    occupied_rooms = Room.objects.filter(is_active=True, status='occupied').count()
    occupied_web = Room.objects.filter(is_active=True, status='occupied', sales_channel='web').count()
    occupied_door = Room.objects.filter(is_active=True, status='occupied', sales_channel='puerta').count()
    
    maintenance_rooms = Room.objects.filter(is_active=True, status='maintenance').count()

    # Check-ins y check-outs del día
    todays_checkins = Reservation.objects.filter(
        check_in=today,
        status__in=['confirmed', 'payment_uploaded']
    )
    todays_checkouts = Reservation.objects.filter(
        check_out=today,
        status='confirmed'
    )

    # Comprobantes pendientes (habitaciones)
    pending_payments = PaymentProof.objects.filter(verification_status='pending').order_by('-payment_date')

    # Todas las reservaciones de habitaciones
    all_reservations, status_filter, service_filter = _get_filtered_reservations(request)

    # ========== ESTADÍSTICAS SPA/GYM ==========
    spa_total = ServiceReservation.objects.filter(service_category='spa').count()
    spa_pending = ServiceReservation.objects.filter(service_category='spa', status='pending').count()
    spa_uploaded = ServiceReservation.objects.filter(service_category='spa', status='payment_uploaded').count()
    spa_confirmed = ServiceReservation.objects.filter(service_category='spa', status='confirmed').count()
    spa_cancelled = ServiceReservation.objects.filter(service_category='spa', status='cancelled').count()
    
    gym_total = ServiceReservation.objects.filter(service_category='gym').count()
    gym_pending = ServiceReservation.objects.filter(service_category='gym', status='pending').count()
    gym_uploaded = ServiceReservation.objects.filter(service_category='gym', status='payment_uploaded').count()
    gym_confirmed = ServiceReservation.objects.filter(service_category='gym', status='confirmed').count()
    gym_cancelled = ServiceReservation.objects.filter(service_category='gym', status='cancelled').count()
    
    service_total = spa_total + gym_total
    service_pending = spa_pending + gym_pending
    service_uploaded = spa_uploaded + gym_uploaded
    service_confirmed = spa_confirmed + gym_confirmed
    service_cancelled = spa_cancelled + gym_cancelled
    
    service_income = ServiceReservation.objects.filter(
        status__in=['confirmed', 'completed']
    ).aggregate(total=Sum('price'))['total'] or 0

    # Comprobantes pendientes de servicios
    pending_service_payments = ServicePaymentProof.objects.filter(verification_status='pending').order_by('-payment_date')

    # Todas las reservaciones de servicios
    all_service_reservations, svc_status_filter, svc_cat_filter = _get_filtered_service_reservations(request)

    # Consultas de eventos
    event_inquiries = EventInquiry.objects.all().order_by('-created_at')
    total_event_inquiries = event_inquiries.count()
    unread_events = event_inquiries.filter(is_read=False).count()

    context = {
        'mode': mode,
        'is_operador_aqua': _is_operador_aqua(request.user),
        # Habitaciones
        'total_reservations': total_reservations,
        'pending_reservations': pending_reservations,
        'payment_uploaded': payment_uploaded,
        'confirmed_reservations': confirmed_reservations,
        'cancelled_reservations': cancelled_reservations,
        'completed_reservations': completed_reservations,
        'total_income': total_income,
        'total_rooms': total_rooms,
        'available_rooms': available_rooms,
        'available_web': available_web,
        'available_door': available_door,
        'occupied_rooms': occupied_rooms,
        'occupied_web': occupied_web,
        'occupied_door': occupied_door,
        'maintenance_rooms': maintenance_rooms,
        'todays_checkins': todays_checkins,
        'todays_checkouts': todays_checkouts,
        'pending_payments': pending_payments,
        'all_reservations': all_reservations,
        'status_filter': status_filter,
        'service_filter': service_filter,
        'status_choices': Reservation.STATUS_CHOICES,
        'service_choices': Reservation.SERVICE_CHOICES,
        # Spa/Gym
        'spa_total': spa_total,
        'spa_pending': spa_pending,
        'spa_uploaded': spa_uploaded,
        'spa_confirmed': spa_confirmed,
        'spa_cancelled': spa_cancelled,
        'gym_total': gym_total,
        'gym_pending': gym_pending,
        'gym_uploaded': gym_uploaded,
        'gym_confirmed': gym_confirmed,
        'gym_cancelled': gym_cancelled,
        'service_total': service_total,
        'service_pending': service_pending,
        'service_uploaded': service_uploaded,
        'service_confirmed': service_confirmed,
        'service_cancelled': service_cancelled,
        'service_income': service_income,
        'pending_service_payments': pending_service_payments,
        'all_service_reservations': all_service_reservations,
        'svc_status_filter': svc_status_filter,
        'svc_cat_filter': svc_cat_filter,
        'svc_status_choices': ServiceReservation.STATUS_CHOICES,
        'svc_cat_choices': ServiceReservation.CATEGORY_CHOICES,
        # Eventos
        'event_inquiries': event_inquiries,
        'total_event_inquiries': total_event_inquiries,
        'unread_events': unread_events,
        'event_type_choices': EventInquiry.EVENT_TYPE_CHOICES,
        'salon_choices': EventInquiry.SALON_CHOICES,
        'is_readonly': _is_recepcionista(request.user),
    }
    return render(request, 'staff/dashboard.html', context)


@staff_required
def reservation_detail(request, reservation_id):
    """Detalle completo de una reservación"""
    reservation = get_object_or_404(Reservation, id=reservation_id)
    payments = reservation.payments.all().order_by('-payment_date')

    can_delete = request.user.is_superuser or request.user.groups.filter(name='Super Administradores').exists()
    context = {
        'reservation': reservation,
        'payments': payments,
        'is_readonly': _is_recepcionista(request.user),
        'can_delete': can_delete,
    }
    return render(request, 'staff/reservation_details.html', context)


@staff_required
def service_reservation_detail(request, reservation_id):
    """Detalle completo de una reservación de servicio Spa/Gym"""
    reservation = get_object_or_404(ServiceReservation, id=reservation_id)
    payments = reservation.payments.all().order_by('-payment_date')

    can_delete = request.user.is_superuser or request.user.groups.filter(name='Super Administradores').exists()
    context = {
        'reservation': reservation,
        'payments': payments,
        'is_readonly': _is_recepcionista(request.user),
        'is_service': True,
        'can_delete': can_delete,
    }
    return render(request, 'staff/reservation_details.html', context)


def _send_service_email(request, reservation, payment, action, notes=''):
    """Enviar correo de confirmación/rechazo para servicios Spa/Gym"""
    customer_email = reservation.customer.user.email
    if not customer_email:
        return

    portal_url = request.build_absolute_uri('/')

    if action == 'verify':
        context = {
            'customer_name': reservation.customer.user.first_name,
            'reservation_id': reservation.id,
            'service_name': reservation.service_name,
            'service_category': reservation.get_service_category_display(),
            'preferred_date': reservation.preferred_date.strftime('%d/%m/%Y'),
            'portal_url': portal_url,
            'year': date.today().year,
        }
        html_message = render_to_string('staff/emails/spa_gym_verified.html', context)
        subject = f'Confirmación de Reserva - {reservation.get_service_category_display()}'
        text_content = f'Hola {reservation.customer.user.first_name},\n\nTu pago ha sido verificado y tu reserva de {reservation.get_service_category_display()} está confirmada.\n\n¡Gracias por elegir D\'Spa Hotel!'
    else:
        context = {
            'customer_name': reservation.customer.user.first_name,
            'reservation_id': reservation.id,
            'notes': notes,
            'portal_url': portal_url,
            'year': date.today().year,
        }
        html_message = render_to_string('staff/emails/spa_gym_rejected.html', context)
        subject = 'Problema con tu Pago de Servicio'
        text_content = f'Hola {reservation.customer.user.first_name},\n\nHemos detectado un problema con tu comprobante de pago. Por favor, sube un nuevo comprobante.'

    from_email = settings.DEFAULT_FROM_EMAIL if hasattr(settings, 'DEFAULT_FROM_EMAIL') else 'noreply@dspahotel.com'
    msg = EmailMultiAlternatives(subject, text_content, from_email, [customer_email])
    msg.attach_alternative(html_message, "text/html")

    logo_path = os.path.join(settings.BASE_DIR, 'static', 'images', 'logo', 'logo de empresa.PNG')
    if os.path.exists(logo_path):
        with open(logo_path, 'rb') as img:
            logo_image = MIMEImage(img.read())
            logo_image.add_header('Content-ID', '<logo>')
            msg.attach(logo_image)

    try:
        msg.send(fail_silently=False)
    except Exception:
        messages.warning(request, 'La acción se completó, pero no se pudo enviar el correo de notificación al cliente.')


def _get_client_name(customer):
    """Retorna el nombre completo del cliente o su usuario."""
    user = customer.user
    return user.get_full_name().strip() or user.username


def _get_reservation_concept(reservation):
    """Retorna una descripción legible de la habitación o servicio reservado."""
    if reservation.room:
        return f'Habitación {reservation.room.room_number} - {reservation.room.get_room_type_display()}'
    return reservation.get_service_type_display()


def _format_payment_audit_description(status_label, customer, concept, amount, notes=''):
    """Genera una descripción legible para auditoría con el nombre del cliente y sin IDs técnicos."""
    client_name = _get_client_name(customer)
    desc = f'{status_label} del cliente {client_name} ({concept}, monto: ${amount}).'
    clean_notes = (notes or '').strip()
    if clean_notes:
        desc += f' Nota: {clean_notes}'
    return desc


@can_edit_services_required
def verify_service_payment(request, payment_id):
    """Verificar o rechazar un comprobante de pago de servicio"""
    payment = get_object_or_404(ServicePaymentProof, id=payment_id)

    if request.method == 'POST':
        action = request.POST.get('action')
        notes = request.POST.get('staff_notes', '')
        payment.staff_notes = notes
        svc_res = payment.service_reservation
        concept = f'{svc_res.get_service_category_display()} - {svc_res.service_name}'

        if action == 'verify':
            payment.verification_status = 'verified'
            payment.save()
            svc_res.status = 'confirmed'
            svc_res.save()
            messages.success(request, f'Pago verificado. Reserva de servicio #{svc_res.id} confirmada.')
            log_audit(
                request,
                'service_verify',
                _format_payment_audit_description('Pago confirmado', svc_res.customer, concept, payment.amount, notes),
            )
            _send_service_email(request, svc_res, payment, 'verify')

        elif action == 'reject':
            payment.verification_status = 'rejected'
            payment.save()
            svc_res.status = 'pending'
            svc_res.save()
            messages.warning(request, f'Pago rechazado para Reserva de servicio #{svc_res.id}.')
            log_audit(
                request,
                'service_reject',
                _format_payment_audit_description('Pago rechazado', svc_res.customer, concept, payment.amount, notes),
            )
            _send_service_email(request, svc_res, payment, 'reject', notes)

        return redirect('staff_service_detail', reservation_id=payment.service_reservation.id)

    context = {
        'payment': payment,
        'reservation': payment.service_reservation,
        'is_service': True,
    }
    return render(request, 'staff/verify_payment.html', context)


@can_edit_services_required
def update_service_status(request, reservation_id):
    """Actualizar estado de una reservación de servicio"""
    reservation = get_object_or_404(ServiceReservation, id=reservation_id)

    if request.method == 'POST':
        new_status = request.POST.get('status')
        if new_status in dict(ServiceReservation.STATUS_CHOICES):
            old_status = reservation.status
            reservation.status = new_status
            reservation.save()

            status_labels = dict(ServiceReservation.STATUS_CHOICES)
            old_label = status_labels.get(old_status, old_status)
            new_label = status_labels.get(new_status, new_status)
            client_name = _get_client_name(reservation.customer)
            messages.success(
                request,
                f'Servicio #{reservation.id} actualizado de "{old_label}" a "{new_label}".'
            )
            log_audit(
                request,
                'service_status',
                f'Servicio del cliente {client_name} ({reservation.get_service_category_display()} - {reservation.service_name}, fecha: {reservation.preferred_date.strftime("%d/%m/%Y")}) actualizado de "{old_label}" a "{new_label}".',
            )

    return redirect('staff_service_detail', reservation_id=reservation.id)


@superuser_required
def delete_service_reservation(request, reservation_id):
    """Eliminar una reservación de servicio Spa/Gym (solo superusuario)"""
    reservation = get_object_or_404(ServiceReservation, id=reservation_id)

    if request.method == 'POST':
        res_id = reservation.id
        category_name = reservation.get_service_category_display()
        service_name = reservation.service_name
        client_name = _get_client_name(reservation.customer)
        pref_date = reservation.preferred_date.strftime('%d/%m/%Y')
        reservation.delete()
        messages.success(request, f'Reservación de {category_name} #{res_id} eliminada exitosamente del sistema.')
        log_audit(
            request,
            'service_delete',
            f'Reservación de {category_name} ({service_name}) del cliente {client_name} (fecha: {pref_date}) eliminada del sistema.',
        )
        return redirect(f"{reverse('staff_dashboard')}?mode=spa_gym")

    return redirect('staff_service_detail', reservation_id=reservation.id)


@staff_required
def mark_event_read(request, inquiry_id):
    """Marcar una consulta de evento como leída o respondida"""
    inquiry = get_object_or_404(EventInquiry, id=inquiry_id)
    if request.method == 'POST':
        action = request.POST.get('action', 'read')
        action_labels = {'respond': 'respondida', 'unread': 'no leída', 'read': 'leída'}
        if action == 'respond':
            inquiry.is_responded = True
            inquiry.is_read = True
            messages.success(request, f'Consulta #{inquiry.id} de {inquiry.name} marcada como respondida.')
        elif action == 'unread':
            inquiry.is_read = False
            inquiry.is_responded = False
            messages.info(request, f'Consulta #{inquiry.id} marcada como no leída.')
        else:
            inquiry.is_read = True
            messages.success(request, f'Consulta #{inquiry.id} de {inquiry.name} marcada como leída.')
        inquiry.save()
        log_audit(
            request,
            'event_read',
            f'Consulta de evento de {inquiry.name} ({inquiry.get_event_type_display()}, {inquiry.get_salon_preference_display()}) marcada como {action_labels.get(action, action)}.',
        )
    return redirect('staff_dashboard')


@staff_required
def create_event_inquiry_staff(request):
    """Permitir al personal registrar una consulta de salón presencial o telefónica"""
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        email = request.POST.get('email', '').strip()
        phone = request.POST.get('phone', '').strip()
        event_type = request.POST.get('event_type', '')
        salon_preference = request.POST.get('salon_preference', '')
        estimated_guests = request.POST.get('estimated_guests', 1)
        preferred_date = request.POST.get('preferred_date', '')
        message = request.POST.get('message', '').strip()

        if name and event_type and salon_preference and preferred_date:
            from datetime import datetime
            try:
                date_obj = datetime.strptime(preferred_date, '%Y-%m-%d').date()
            except ValueError:
                date_obj = None

            if date_obj:
                inquiry = EventInquiry.objects.create(
                    name=name,
                    email=email or 'N/A',
                    phone=phone or 'N/A',
                    event_type=event_type,
                    salon_preference=salon_preference,
                    estimated_guests=int(estimated_guests or 1),
                    preferred_date=date_obj,
                    message=message or 'Consulta registrada directamente por recepción.',
                    is_read=True,
                )
                messages.success(request, f'Consulta de salón #{inquiry.id} para "{inquiry.name}" registrada exitosamente.')
                log_audit(
                    request,
                    'event_created',
                    f'Consulta de salón para {inquiry.name} ({inquiry.get_event_type_display()}, {inquiry.get_salon_preference_display()}, fecha: {date_obj.strftime("%d/%m/%Y")}) registrada por personal.',
                )
            else:
                messages.error(request, 'La fecha del evento no es válida.')
        else:
            messages.error(request, 'Por favor complete todos los campos obligatorios.')

    return redirect('staff_dashboard')


@can_edit_required
def delete_event_inquiry(request, inquiry_id):
    """Eliminar consulta de salón"""
    inquiry = get_object_or_404(EventInquiry, id=inquiry_id)
    if request.method == 'POST':
        inquiry_name = inquiry.name
        event_label = inquiry.get_event_type_display()
        salon_label = inquiry.get_salon_preference_display()
        inquiry.delete()
        messages.success(request, f'Consulta #{inquiry_id} eliminada.')
        log_audit(request, 'event_deleted', f'Consulta de evento de {inquiry_name} ({event_label}, {salon_label}) eliminada.')
    return redirect('staff_dashboard')


@can_edit_required
def verify_payment(request, payment_id):
    """Verificar o rechazar un comprobante de pago"""
    payment = get_object_or_404(PaymentProof, id=payment_id)

    if request.method == 'POST':
        action = request.POST.get('action')
        notes = request.POST.get('staff_notes', '')
        payment.staff_notes = notes
        reservation = payment.reservation
        concept = (
            f'Habitación {reservation.room.room_number} - {reservation.room.get_room_type_display()}'
            if reservation.room
            else reservation.get_service_type_display()
        )

        if action == 'verify':
            payment.verification_status = 'verified'
            payment.save()
            reservation.status = 'confirmed'
            reservation.save()
            if reservation.room:
                reservation.room.status = 'reserved'
                reservation.room.save()
            messages.success(request, f'Pago verificado. Reservación #{reservation.id} confirmada.')
            log_audit(
                request,
                'verify_payment',
                _format_payment_audit_description('Pago confirmado', reservation.customer, concept, payment.amount, notes),
            )
            
            # Enviar correo de confirmación
            customer_email = payment.reservation.customer.user.email
            if customer_email:
                logo_url = request.build_absolute_uri(static('images/logo/logo de empresa.PNG'))
                portal_url = request.build_absolute_uri('/')
                
                context = {
                    'customer_name': payment.reservation.customer.user.first_name,
                    'reservation_id': payment.reservation.id,
                    'service_name': payment.reservation.get_service_type_display(),
                    'check_in': payment.reservation.check_in.strftime('%d/%m/%Y'),
                    'check_out': payment.reservation.check_out.strftime('%d/%m/%Y'),
                    'portal_url': portal_url,
                    'year': date.today().year,
                }
                html_message = render_to_string('staff/emails/payment_verified.html', context)
                
                subject = 'Confirmación de Pago y Reservación'
                text_content = f'Hola {payment.reservation.customer.user.first_name},\n\nTu pago ha sido verificado y tu reservación está confirmada.\n\n¡Gracias por elegir DSPA Hotel!'
                from_email = settings.DEFAULT_FROM_EMAIL if hasattr(settings, 'DEFAULT_FROM_EMAIL') else 'noreply@dspahotel.com'
                
                msg = EmailMultiAlternatives(subject, text_content, from_email, [customer_email])
                msg.attach_alternative(html_message, "text/html")
                
                logo_path = os.path.join(settings.BASE_DIR, 'static', 'images', 'logo', 'logo de empresa.PNG')
                if os.path.exists(logo_path):
                    with open(logo_path, 'rb') as img:
                        logo_image = MIMEImage(img.read())
                        logo_image.add_header('Content-ID', '<logo>')
                        msg.attach(logo_image)
                        
                try:
                    msg.send(fail_silently=False)
                except Exception:
                    messages.warning(request, 'La acción se completó, pero no se pudo enviar el correo de notificación al cliente.')

        elif action == 'reject':
            payment.verification_status = 'rejected'
            payment.save()
            reservation.status = 'pending'
            reservation.save()
            messages.warning(request, f'Pago rechazado para Reservación #{reservation.id}.')
            log_audit(
                request,
                'reject_payment',
                _format_payment_audit_description('Pago rechazado', reservation.customer, concept, payment.amount, notes),
            )
            
            # Enviar correo de rechazo
            customer_email = payment.reservation.customer.user.email
            if customer_email:
                logo_url = request.build_absolute_uri(static('images/logo/logo de empresa.PNG'))
                portal_url = request.build_absolute_uri('/')
                
                context = {
                    'customer_name': payment.reservation.customer.user.first_name,
                    'reservation_id': payment.reservation.id,
                    'notes': notes,
                    'portal_url': portal_url,
                    'year': date.today().year,
                }
                html_message = render_to_string('staff/emails/payment_rejected.html', context)
                
                reason = f"Notas del personal: {notes}\n" if notes else ""
                subject = 'Problema con tu Pago de Reservación'
                text_content = f'Hola {payment.reservation.customer.user.first_name},\n\nHemos detectado un problema al verificar el pago de su reservación. El comprobante subido ha sido rechazado.\n\n{reason}Por favor, contacta con nosotros para más información o sube un nuevo comprobante.\n\nAtentamente,\nEl equipo de DSPA Hotel.'
                from_email = settings.DEFAULT_FROM_EMAIL if hasattr(settings, 'DEFAULT_FROM_EMAIL') else 'noreply@dspahotel.com'
                
                msg = EmailMultiAlternatives(subject, text_content, from_email, [customer_email])
                msg.attach_alternative(html_message, "text/html")
                
                logo_path = os.path.join(settings.BASE_DIR, 'static', 'images', 'logo', 'logo de empresa.PNG')
                if os.path.exists(logo_path):
                    with open(logo_path, 'rb') as img:
                        logo_image = MIMEImage(img.read())
                        logo_image.add_header('Content-ID', '<logo>')
                        msg.attach(logo_image)
                        
                try:
                    msg.send(fail_silently=False)
                except Exception:
                    messages.warning(request, 'La acción se completó, pero no se pudo enviar el correo de notificación al cliente.')

        return redirect('staff_reservation_detail', reservation_id=payment.reservation.id)

    context = {
        'payment': payment,
        'reservation': payment.reservation,
    }
    return render(request, 'staff/verify_payment.html', context)


@can_edit_required
def update_reservation_status(request, reservation_id):
    """Actualizar estado de una reservación"""
    reservation = get_object_or_404(Reservation, id=reservation_id)

    if request.method == 'POST':
        new_status = request.POST.get('status')
        if new_status in dict(Reservation.STATUS_CHOICES):
            old_status = reservation.status
            reservation.status = new_status
            reservation.save()

            # Actualizar estado de habitación si aplica
            if reservation.room:
                if new_status == 'confirmed':
                    reservation.room.status = 'reserved'
                elif new_status == 'completed' or new_status == 'cancelled':
                    reservation.room.status = 'available'
                reservation.room.save()

            status_labels = dict(Reservation.STATUS_CHOICES)
            old_label = status_labels.get(old_status, old_status)
            new_label = status_labels.get(new_status, new_status)
            client_name = _get_client_name(reservation.customer)
            concept = _get_reservation_concept(reservation)
            messages.success(
                request,
                f'Reservación #{reservation.id} actualizada de "{old_label}" a "{new_label}".'
            )
            log_audit(
                request,
                'update_status',
                f'Reservación del cliente {client_name} ({concept}, {reservation.check_in.strftime("%d/%m/%Y")} al {reservation.check_out.strftime("%d/%m/%Y")}) actualizada de "{old_label}" a "{new_label}".',
            )

    return redirect('staff_reservation_detail', reservation_id=reservation.id)


@superuser_required
def delete_reservation(request, reservation_id):
    """Eliminar una reservación del sistema (solo superusuario)"""
    reservation = get_object_or_404(Reservation, id=reservation_id)

    if request.method == 'POST':
        res_id = reservation.id
        client_name = _get_client_name(reservation.customer)
        concept = _get_reservation_concept(reservation)
        check_in_str = reservation.check_in.strftime('%d/%m/%Y')
        check_out_str = reservation.check_out.strftime('%d/%m/%Y')
        # Liberar habitación si tenía una asignada
        if reservation.room:
            reservation.room.status = 'available'
            reservation.room.save()
        reservation.delete()
        messages.success(request, f'Reservación #{res_id} eliminada exitosamente del sistema.')
        log_audit(
            request,
            'delete_reservation',
            f'Reservación del cliente {client_name} ({concept}, {check_in_str} al {check_out_str}) eliminada del sistema.',
        )
        return redirect('staff_dashboard')

    return redirect('staff_reservation_detail', reservation_id=reservation.id)

@staff_required
def room_management(request):
    """Gestión de habitaciones"""
    readonly = _is_recepcionista(request.user)
    rooms, floor_filter, channel_filter, type_filter = _get_filtered_rooms(request)

    if request.method == 'POST' and not readonly:
        room_id = request.POST.get('room_id')
        new_status = request.POST.get('status')
        new_channel = request.POST.get('sales_channel')
        room = get_object_or_404(Room, id=room_id)

        if new_status:
            room.status = new_status
        if new_channel:
            room.sales_channel = new_channel

        room.save()
        messages.success(request, f'Habitación {room.room_number} actualizada.')
        log_audit(
            request,
            'room_update',
            f'Habitación {room.room_number} ({room.get_room_type_display()}) actualizada. Estado: {room.get_status_display()}, Canal: {room.get_sales_channel_display()}.',
        )
    elif request.method == 'POST' and readonly:
        messages.error(request, 'No tienes permisos para modificar habitaciones.')

    # Pisos disponibles para el filtro
    floors = sorted(set(Room.objects.values_list('floor', flat=True)))

    context = {
        'rooms': rooms,
        'is_readonly': readonly,
        'floors': floors,
        'floor_filter': floor_filter,
        'channel_filter': channel_filter,
        'type_filter': type_filter,
    }
    return render(request, 'staff/room_management.html', context)


# ============================================================
# GESTION DE USUARIOS DE ADMINISTRACION
# Solo accesible por el superusuario
# ============================================================

ROLE_CHOICES = [
    ('super_admin', 'Super Administrador'),
    ('encargado_reservas', 'Encargado de Reservaciones'),
    ('recepcionista', 'Recepcionista de Datos'),
    ('operador_aqua', 'Operador Aqua Spa Gym'),
]

ROLE_DESCRIPTIONS = {
    'super_admin': 'Acceso total al sistema. Puede crear, editar, eliminar y gestionar usuarios.',
    'encargado_reservas': 'Puede ver, crear y editar reservaciones y planillas. No puede eliminar ni gestionar usuarios.',
    'recepcionista': 'Solo lectura. Puede ver información pero no crear, editar ni eliminar nada.',
    'operador_aqua': 'Gestiona solo las reservaciones de Spa y Gimnasio. No tiene acceso a habitaciones ni gestión de usuarios.',
}

ROLE_TO_GROUP = {
    'super_admin': 'Super Administradores',
    'encargado_reservas': 'Encargados de Reservaciones',
    'recepcionista': 'Recepcionistas de Datos',
    'operador_aqua': 'Operadores Aqua Spa Gym',
}


def _get_user_role(user):
    """Obtener el rol de un usuario basado en sus grupos"""
    if user.is_superuser:
        return 'super_admin'
    if user.groups.filter(name='Encargados de Reservaciones').exists():
        return 'encargado_reservas'
    if user.groups.filter(name='Operadores Aqua Spa Gym').exists():
        return 'operador_aqua'
    if user.groups.filter(name='Recepcionistas de Datos').exists():
        return 'recepcionista'
    return 'sin_rol'


def _get_user_role_display(user):
    """Obtener el nombre visible del rol"""
    role = _get_user_role(user)
    role_dict = dict(ROLE_CHOICES)
    return role_dict.get(role, 'Sin Rol')


@superuser_required
def user_management(request):
    """Vista principal: lista todos los usuarios staff"""
    staff_users = User.objects.filter(is_staff=True).order_by('-is_superuser', 'username')

    users_with_roles = []
    for user in staff_users:
        users_with_roles.append({
            'user': user,
            'role': _get_user_role(user),
            'role_display': _get_user_role_display(user),
        })

    context = {
        'users_with_roles': users_with_roles,
        'role_choices': ROLE_CHOICES,
        'role_descriptions': ROLE_DESCRIPTIONS,
    }
    return render(request, 'staff/user_management.html', context)


@superuser_required
def create_user(request):
    """Crear un nuevo usuario de administración"""
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '').strip()
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        email = request.POST.get('email', '').strip()
        role = request.POST.get('role', '')

        # Validaciones
        errors = []
        if not username:
            errors.append('El nombre de usuario es obligatorio.')
        if not password:
            errors.append('La contraseña es obligatoria.')
        if len(password) < 6:
            errors.append('La contraseña debe tener al menos 6 caracteres.')
        if not role or role not in dict(ROLE_CHOICES):
            errors.append('Debe seleccionar un rol válido.')
        if User.objects.filter(username=username).exists():
            errors.append(f'El usuario "{username}" ya existe.')

        if errors:
            for error in errors:
                messages.error(request, error)
            return redirect('user_management')

        # Crear usuario
        user = User.objects.create_user(
            username=username,
            password=password,
            first_name=first_name,
            last_name=last_name,
            email=email,
        )
        user.is_staff = True

        if role == 'super_admin':
            user.is_superuser = True

        user.save()

        # Asignar grupo
        group_name = ROLE_TO_GROUP.get(role)
        if group_name:
            group, _ = Group.objects.get_or_create(name=group_name)
            user.groups.clear()
            user.groups.add(group)

        messages.success(
            request,
            f'Usuario "{username}" creado exitosamente con rol "{dict(ROLE_CHOICES)[role]}".'
        )
        log_audit(request, 'create_user', f'Usuario "{username}" creado con rol "{dict(ROLE_CHOICES)[role]}".')
        return redirect('user_management')

    return redirect('user_management')


@superuser_required
def edit_user(request, user_id):
    """Editar un usuario existente"""
    target_user = get_object_or_404(User, id=user_id, is_staff=True)

    if request.method == 'POST':
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        email = request.POST.get('email', '').strip()
        role = request.POST.get('role', '')
        new_password = request.POST.get('new_password', '').strip()

        # No permitir que el superusuario se cambie su propio rol
        if target_user == request.user and role != 'super_admin':
            messages.error(request, 'No puedes cambiar tu propio rol de Super Administrador.')
            return redirect('user_management')

        # Actualizar datos
        target_user.first_name = first_name
        target_user.last_name = last_name
        target_user.email = email

        if role:
            # Actualizar superuser status
            target_user.is_superuser = (role == 'super_admin')

            # Actualizar grupo
            group_name = ROLE_TO_GROUP.get(role)
            if group_name:
                group, _ = Group.objects.get_or_create(name=group_name)
                target_user.groups.clear()
                target_user.groups.add(group)

        if new_password and len(new_password) >= 6:
            target_user.set_password(new_password)

        target_user.save()
        messages.success(request, f'Usuario "{target_user.username}" actualizado exitosamente.')
        log_audit(request, 'edit_user', f'Usuario "{target_user.username}" editado.')
        return redirect('user_management')

    # GET: mostrar formulario con datos actuales
    context = {
        'target_user': target_user,
        'current_role': _get_user_role(target_user),
        'role_choices': ROLE_CHOICES,
        'role_descriptions': ROLE_DESCRIPTIONS,
    }
    return render(request, 'staff/edit_user.html', context)


@superuser_required
def delete_user(request, user_id):
    """Eliminar un usuario staff"""
    target_user = get_object_or_404(User, id=user_id, is_staff=True)

    if target_user == request.user:
        messages.error(request, 'No puedes eliminar tu propia cuenta.')
        return redirect('user_management')

    if request.method == 'POST':
        username = target_user.username
        target_user.delete()
        messages.success(request, f'Usuario "{username}" eliminado exitosamente.')
        log_audit(request, 'delete_user', f'Usuario "{username}" eliminado del sistema.')

    return redirect('user_management')


# ============================================================
# HISTORIAL DE AUDITORÍA
# Solo accesible por el superusuario
# ============================================================

@superuser_required
def audit_log_view(request):
    """Vista del historial de auditoría"""
    logs, action_filter, user_filter, date_from, date_to = _get_filtered_audit_logs(request)

    logs = logs[:300]
    staff_users = User.objects.filter(is_staff=True).order_by('username')

    context = {
        'logs': logs,
        'action_choices': AuditLog.ACTION_CHOICES,
        'action_filter': action_filter,
        'user_filter': user_filter,
        'date_from': date_from,
        'date_to': date_to,
        'staff_users': staff_users,
    }
    return render(request, 'staff/audit_log.html', context)


# ============================================================
# RESPALDO Y RESTAURACIÓN DE BASE DE DATOS
# Solo accesible por el superusuario
# ============================================================

def _parse_backup_entry(file_path):
    """Extrae metadatos visuales (origen, fecha, tamaño) de un archivo de respaldo."""
    stem = file_path.stem
    if stem.startswith('db_backup_auto_'):
        origin = 'Automático'
        date_part = stem.replace('db_backup_auto_', '', 1)
    elif stem.startswith('db_backup_upload_'):
        origin = 'Importado'
        date_part = stem.replace('db_backup_upload_', '', 1)
    elif stem.startswith('db_pre_restore_'):
        origin = 'Seguridad'
        date_part = stem.replace('db_pre_restore_', '', 1)
    else:
        origin = 'Manual'
        date_part = stem.replace('db_backup_', '', 1)

    date_token = '_'.join(date_part.split('_')[:2])
    try:
        file_date = datetime.strptime(date_token, '%Y%m%d_%H%M%S')
    except ValueError:
        file_date = datetime.fromtimestamp(file_path.stat().st_mtime)

    size_mb = file_path.stat().st_size / (1024 * 1024)
    return {
        'name': file_path.name,
        'size': f'{size_mb:.2f} MB',
        'date': file_date,
        'origin': origin,
    }


@superuser_required
def backup_database(request):
    """Vista principal de respaldos, programación automática y creación manual"""
    backup_dir = get_backup_dir()

    if request.method == 'POST':
        try:
            backup_name, _ = create_sqlite_backup(prefix='db_backup_')
            log_audit(request, 'backup_created', f'Respaldo de base de datos creado: {backup_name}')
            messages.success(request, f'Respaldo creado exitosamente: {backup_name}')
        except Exception as e:
            messages.error(request, f'Error al crear el respaldo: {str(e)}')

        return redirect('backup_restore')

    # Verificar si corresponde ejecutar un respaldo automático pendiente
    check_and_run_scheduled_backup()

    backup_settings = BackupSettings.objects.first()
    if not backup_settings:
        backup_settings = BackupSettings.objects.create()

    next_auto_backup = None
    if backup_settings.is_enabled and backup_settings.last_auto_backup:
        next_auto_backup = backup_settings.last_auto_backup + timedelta(minutes=backup_settings.interval_minutes)

    preset_values = [val for val, _ in BackupSettings.INTERVAL_CHOICES]
    is_custom_interval = backup_settings.interval_minutes not in preset_values

    custom_value = backup_settings.interval_minutes
    custom_unit = 'minutes'
    if backup_settings.interval_minutes >= 1440 and backup_settings.interval_minutes % 1440 == 0:
        custom_value = backup_settings.interval_minutes // 1440
        custom_unit = 'days'
    elif backup_settings.interval_minutes >= 60 and backup_settings.interval_minutes % 60 == 0:
        custom_value = backup_settings.interval_minutes // 60
        custom_unit = 'hours'

    # Listar respaldos existentes
    backups = []
    if backup_dir.exists():
        for f in sorted(backup_dir.glob('db_backup_*.sqlite3'), reverse=True):
            backups.append(_parse_backup_entry(f))

    # También listar los respaldos de seguridad (pre-restore)
    safety_backups = []
    if backup_dir.exists():
        for f in sorted(backup_dir.glob('db_pre_restore_*.sqlite3'), reverse=True):
            safety_backups.append(_parse_backup_entry(f))

    context = {
        'backups': backups,
        'safety_backups': safety_backups,
        'backup_settings': backup_settings,
        'interval_choices': BackupSettings.INTERVAL_CHOICES,
        'is_custom_interval': is_custom_interval,
        'custom_value': custom_value,
        'custom_unit': custom_unit,
        'next_auto_backup': next_auto_backup,
    }
    return render(request, 'staff/backup_restore.html', context)


@superuser_required
def update_backup_schedule(request):
    """Configurar la frecuencia y activación de respaldos automáticos"""
    if request.method == 'POST':
        is_enabled = request.POST.get('is_enabled') == 'on'
        preset_interval = request.POST.get('preset_interval', '1440')

        interval_minutes = None
        if preset_interval == 'custom':
            try:
                custom_value = int(request.POST.get('custom_value', '0'))
            except (TypeError, ValueError):
                custom_value = 0
            custom_unit = request.POST.get('custom_unit', 'hours')

            if custom_value < 1:
                messages.error(request, 'El valor personalizado debe ser mayor o igual a 1.')
                return redirect('backup_restore')

            multiplier = {'minutes': 1, 'hours': 60, 'days': 1440}.get(custom_unit, 60)
            interval_minutes = custom_value * multiplier
            if interval_minutes > 525600:
                messages.error(request, 'El intervalo máximo permitido es de 365 días.')
                return redirect('backup_restore')
        else:
            try:
                interval_minutes = int(preset_interval)
            except (TypeError, ValueError):
                interval_minutes = 0

            if interval_minutes < 1:
                messages.error(request, 'Seleccione una frecuencia de respaldo válida.')
                return redirect('backup_restore')

        config = BackupSettings.objects.first() or BackupSettings.objects.create()
        config.is_enabled = is_enabled
        config.interval_minutes = interval_minutes
        config.save()

        estado_txt = 'activado' if is_enabled else 'desactivado'
        log_audit(
            request,
            'backup_schedule_updated',
            f'Respaldo automático {estado_txt} ({config.interval_display}).',
        )
        messages.success(
            request,
            f'Programación guardada: respaldo automático {estado_txt} ({config.interval_display}).',
        )

    return redirect('backup_restore')


@superuser_required
def upload_backup(request):
    """Subir e importar un archivo de respaldo SQLite descargado previamente"""
    if request.method == 'POST':
        uploaded_file = request.FILES.get('backup_file')
        if not uploaded_file:
            messages.error(request, 'Debe seleccionar un archivo de base de datos (.sqlite3 o .db).')
            return redirect('backup_restore')

        original_name = uploaded_file.name.lower()
        if not (original_name.endswith('.sqlite3') or original_name.endswith('.db')):
            messages.error(request, 'Formato no válido. Solo se permiten archivos .sqlite3 o .db.')
            return redirect('backup_restore')

        backup_dir = get_backup_dir()
        import uuid
        temp_path = backup_dir / f'.tmp_upload_{uuid.uuid4().hex}.sqlite3'

        try:
            with open(temp_path, 'wb+') as dest:
                for chunk in uploaded_file.chunks():
                    dest.write(chunk)

            if not validate_sqlite_file(temp_path):
                temp_path.unlink(missing_ok=True)
                messages.error(request, 'El archivo seleccionado no es una base de datos SQLite 3 válida o está dañado.')
                return redirect('backup_restore')

            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            final_name = f'db_backup_upload_{timestamp}.sqlite3'
            final_path = backup_dir / final_name
            counter = 1
            while final_path.exists():
                final_name = f'db_backup_upload_{timestamp}_{counter}.sqlite3'
                final_path = backup_dir / final_name
                counter += 1

            temp_path.replace(final_path)
            log_audit(
                request,
                'backup_uploaded',
                f'Archivo de respaldo importado: {final_name} (original: {uploaded_file.name})',
            )
            messages.success(
                request,
                f'Respaldo "{final_name}" agregado exitosamente a la lista de respaldos disponibles.',
            )
        except Exception as e:
            temp_path.unlink(missing_ok=True)
            messages.error(request, f'Error al importar el archivo de respaldo: {str(e)}')

    return redirect('backup_restore')


@superuser_required
def download_backup(request, filename):
    """Descargar un archivo de respaldo"""
    backup_dir = get_backup_dir()
    file_path = backup_dir / filename

    if not is_valid_backup_filename(filename) or not file_path.exists():
        messages.error(request, 'El archivo de respaldo no existe.')
        return redirect('backup_restore')

    return FileResponse(open(str(file_path), 'rb'), as_attachment=True, filename=filename)


@superuser_required
def delete_backup(request, filename):
    """Eliminar un archivo de respaldo"""
    if request.method == 'POST':
        backup_dir = get_backup_dir()
        file_path = backup_dir / filename

        if is_valid_backup_filename(filename) and file_path.exists():
            file_path.unlink()
            log_audit(request, 'backup_deleted', f'Respaldo eliminado: {filename}')
            messages.success(request, f'Respaldo "{filename}" eliminado exitosamente.')
        else:
            messages.error(request, 'Archivo de respaldo no encontrado.')

    return redirect('backup_restore')


@superuser_required
def restore_database(request):
    """Restaurar la base de datos desde un respaldo"""
    if request.method == 'POST':
        filename = request.POST.get('filename', '')
        backup_dir = get_backup_dir()
        backup_path = backup_dir / filename
        db_path = Path(str(settings.DATABASES['default']['NAME']))

        if not is_valid_backup_filename(filename) or not backup_path.exists():
            messages.error(request, 'El archivo de respaldo no existe.')
            return redirect('backup_restore')

        try:
            # Crear respaldo de seguridad antes de restaurar
            safety_name, _ = create_sqlite_backup(prefix='db_pre_restore_')

            # Cerrar conexiones activas
            from django.db import connections
            for conn in connections.all():
                conn.close()

            # Restaurar
            if db_path.exists():
                shutil.copy2(str(backup_path), str(db_path))

            log_audit(request, 'backup_restored', f'Base de datos restaurada desde: {filename}')

            messages.success(
                request,
                f'Base de datos restaurada exitosamente desde "{filename}". '
                f'Se creó un respaldo de seguridad automático: "{safety_name}".'
            )
        except Exception as e:
            messages.error(request, f'Error al restaurar la base de datos: {str(e)}')

        return redirect('backup_restore')

    return redirect('backup_restore')


# ============================================================
# MANUAL DE USO DEL SISTEMA
# Accesible para todo el staff, contenido según rol
# ============================================================

@staff_required
def user_manual(request):
    """Manual de uso del sistema - contenido filtrado por rol"""
    user_role = _get_user_role(request.user)
    role_display = _get_user_role_display(request.user)

    context = {
        'user_role': user_role,
        'role_display': role_display,
        'is_super_admin': request.user.is_superuser,
        'is_encargado': user_role == 'encargado_reservas',
        'is_recepcionista': user_role == 'recepcionista',
        'is_operador_aqua': user_role == 'operador_aqua',
    }
    return render(request, 'staff/user_manual.html', context)


# ============================================================
# EXPORTACIÓN DE REPORTES EN PDF CON LOGO DEL HOTEL
# ============================================================

def _reservations_section(reservations_qs, status_filter='', service_filter=''):
    """Construye la sección PDF de reservaciones de habitaciones."""
    rows = []
    confirmed_income = 0
    confirmed_count = 0
    pending_count = 0
    uploaded_count = 0

    for r in reservations_qs:
        if r.status in ('confirmed', 'completed'):
            confirmed_income += r.total_price
        if r.status == 'confirmed':
            confirmed_count += 1
        elif r.status == 'pending':
            pending_count += 1
        elif r.status == 'payment_uploaded':
            uploaded_count += 1

        client_name = r.customer.user.get_full_name() or r.customer.user.username
        room_str = f"Hab. {r.room.room_number}" if r.room else "—"
        rows.append([
            f"#{r.id}",
            client_name,
            r.customer.id_document,
            r.get_service_type_display(),
            room_str,
            r.check_in.strftime('%d/%m/%Y'),
            r.check_out.strftime('%d/%m/%Y'),
            f"${r.total_price}",
            r.get_status_display(),
        ])

    return {
        'heading': 'Registro de Reservaciones de Habitaciones',
        'kpis': [
            ('Total Mostradas', len(rows)),
            ('Confirmadas', confirmed_count),
            ('Comprobantes', uploaded_count),
            ('Pendientes', pending_count),
            ('Ingresos Confirmados', f"${confirmed_income}"),
        ],
        'headers': ['#', 'Cliente', 'Documento', 'Servicio', 'Habitación', 'Check-in', 'Check-out', 'Total', 'Estado'],
        'rows': rows,
        'col_widths': [0.55, 1.8, 1.15, 1.0, 0.95, 0.95, 0.95, 0.85, 1.3],
        'align_right_cols': [7],
        'empty_message': 'No hay reservaciones registradas con los filtros aplicados.',
    }


def _services_section(services_qs):
    """Construye la sección PDF de reservaciones Spa & Gym."""
    rows = []
    confirmed_income = 0
    spa_count = 0
    gym_count = 0
    confirmed_count = 0

    for sr in services_qs:
        if sr.status in ('confirmed', 'completed'):
            confirmed_income += sr.price
        if sr.service_category == 'spa':
            spa_count += 1
        else:
            gym_count += 1
        if sr.status == 'confirmed':
            confirmed_count += 1

        client_name = sr.customer.user.get_full_name() or sr.customer.user.username
        time_str = f" ({sr.preferred_time.strftime('%H:%M')})" if sr.preferred_time else ''
        rows.append([
            f"#{sr.id}",
            client_name,
            sr.get_service_category_display(),
            sr.service_name,
            f"{sr.preferred_date.strftime('%d/%m/%Y')}{time_str}",
            str(sr.people_count),
            f"${sr.price}",
            sr.get_status_display(),
        ])

    return {
        'heading': 'Reservaciones de Servicios (AquaSpa & Gimnasio)',
        'kpis': [
            ('Total Servicios', len(rows)),
            ('AquaSpa', spa_count),
            ('Gimnasio', gym_count),
            ('Confirmados', confirmed_count),
            ('Ingresos Confirmados', f"${confirmed_income}"),
        ],
        'headers': ['#', 'Cliente', 'Categoría', 'Servicio / Plan', 'Fecha Preferida', 'Pers.', 'Precio', 'Estado'],
        'rows': rows,
        'col_widths': [0.55, 1.75, 0.95, 2.1, 1.25, 0.55, 0.85, 1.3],
        'align_right_cols': [5, 6],
        'empty_message': 'No hay reservaciones de servicios registradas con los filtros aplicados.',
    }


def _events_section(events_qs):
    """Construye la sección PDF de consultas de salones de eventos."""
    rows = []
    unread_count = 0
    responded_count = 0

    for eq in events_qs:
        if not eq.is_read:
            unread_count += 1
        if eq.is_responded:
            responded_count += 1
        estado = 'Respondida' if eq.is_responded else ('Leída' if eq.is_read else 'Nueva')
        contact_parts = [p for p in [eq.phone if eq.phone != 'N/A' else '', eq.email if eq.email != 'N/A' else ''] if p]
        rows.append([
            f"#{eq.id}",
            timezone.localtime(eq.created_at).strftime('%d/%m/%Y %H:%M'),
            eq.name,
            ' / '.join(contact_parts) or '—',
            eq.get_event_type_display(),
            eq.get_salon_preference_display(),
            str(eq.estimated_guests),
            eq.preferred_date.strftime('%d/%m/%Y'),
            estado,
        ])

    return {
        'heading': 'Consultas de Salones de Eventos',
        'kpis': [
            ('Total Consultas', len(rows)),
            ('Sin Leer', unread_count),
            ('Respondidas', responded_count),
        ],
        'headers': ['#', 'Recibida', 'Cliente', 'Contacto', 'Evento', 'Salón', 'Inv.', 'Fecha Evento', 'Estado'],
        'rows': rows,
        'col_widths': [0.45, 1.1, 1.35, 1.65, 1.0, 1.5, 0.5, 0.95, 0.85],
        'align_right_cols': [6],
        'empty_message': 'No hay consultas de salones de eventos registradas.',
    }


@staff_required
def export_reservations_pdf(request):
    """Exporta a PDF la tabla de reservaciones de habitaciones con filtros activos."""
    if _is_operador_aqua(request.user):
        messages.error(request, 'No tienes permisos para exportar reservaciones de habitaciones.')
        return redirect('staff_dashboard')

    reservations, status_filter, service_filter = _get_filtered_reservations(request)
    filters = []
    if status_filter:
        filters.append(f"Estado: {dict(Reservation.STATUS_CHOICES).get(status_filter, status_filter)}")
    if service_filter:
        filters.append(f"Servicio: {dict(Reservation.SERVICE_CHOICES).get(service_filter, service_filter)}")

    return build_pdf_report(
        filename=f"reservaciones_dspa_{datetime.now().strftime('%Y%m%d_%H%M')}.pdf",
        title='Reporte de Reservaciones',
        subtitle=' | '.join(filters) if filters else 'Todas las reservaciones',
        generated_by=request.user.get_full_name() or request.user.username,
        sections=[_reservations_section(reservations, status_filter, service_filter)],
        landscape_mode=True,
    )


@staff_required
def export_services_pdf(request):
    """Exporta a PDF las reservaciones de servicios Spa y Gimnasio."""
    services, svc_status_filter, svc_cat_filter = _get_filtered_service_reservations(request)
    filters = []
    if svc_status_filter:
        filters.append(f"Estado: {dict(ServiceReservation.STATUS_CHOICES).get(svc_status_filter, svc_status_filter)}")
    if svc_cat_filter:
        filters.append(f"Categoría: {dict(ServiceReservation.CATEGORY_CHOICES).get(svc_cat_filter, svc_cat_filter)}")

    return build_pdf_report(
        filename=f"servicios_spagym_dspa_{datetime.now().strftime('%Y%m%d_%H%M')}.pdf",
        title='Reporte de Servicios AquaSpa & Gimnasio',
        subtitle=' | '.join(filters) if filters else 'Todos los servicios',
        generated_by=request.user.get_full_name() or request.user.username,
        sections=[_services_section(services)],
        landscape_mode=True,
    )


@staff_required
def export_events_pdf(request):
    """Exporta a PDF las consultas de salones de eventos."""
    if _is_operador_aqua(request.user):
        messages.error(request, 'No tienes permisos para exportar consultas de eventos.')
        return redirect('staff_dashboard')

    events = EventInquiry.objects.all().order_by('-created_at')
    return build_pdf_report(
        filename=f"consultas_eventos_dspa_{datetime.now().strftime('%Y%m%d_%H%M')}.pdf",
        title='Reporte de Consultas de Salones de Eventos',
        subtitle='Todas las consultas registradas',
        generated_by=request.user.get_full_name() or request.user.username,
        sections=[_events_section(events)],
        landscape_mode=True,
    )


@staff_required
def export_rooms_pdf(request):
    """Exporta a PDF el inventario de habitaciones con los filtros aplicados."""
    if _is_operador_aqua(request.user):
        messages.error(request, 'No tienes permisos para exportar el inventario de habitaciones.')
        return redirect('staff_dashboard')

    rooms, floor_filter, channel_filter, type_filter = _get_filtered_rooms(request)
    rows = []
    avail_count = 0
    occ_count = 0
    res_count = 0
    maint_count = 0

    for room in rooms:
        if room.status == 'available':
            avail_count += 1
        elif room.status == 'occupied':
            occ_count += 1
        elif room.status == 'reserved':
            res_count += 1
        elif room.status == 'maintenance':
            maint_count += 1
        rows.append([
            room.room_number,
            f"Piso {room.floor}",
            room.get_room_type_display(),
            f"{room.capacity_adults} pers.",
            f"${room.price_per_night} + IVA",
            room.get_sales_channel_display(),
            room.get_status_display(),
        ])

    filters = []
    if floor_filter:
        filters.append(f"Piso {floor_filter}")
    if channel_filter:
        filters.append(f"Canal: {dict(Room.SALES_CHANNEL_CHOICES).get(channel_filter, channel_filter)}")
    if type_filter:
        filters.append(f"Tipo: {dict(Room.ROOM_TYPES).get(type_filter, type_filter)}")

    section = {
        'heading': 'Inventario y Estado de Habitaciones',
        'kpis': [
            ('Total Habitaciones', len(rows)),
            ('Disponibles', avail_count),
            ('Ocupadas', occ_count),
            ('Reservadas', res_count),
            ('Mantenimiento', maint_count),
        ],
        'headers': ['Número', 'Piso', 'Tipo', 'Capacidad', 'Precio/Noche', 'Canal de Venta', 'Estado'],
        'rows': rows,
        'col_widths': [0.85, 0.85, 1.5, 0.9, 1.25, 1.35, 1.2],
        'align_right_cols': [4],
        'empty_message': 'No se encontraron habitaciones con los filtros seleccionados.',
    }

    return build_pdf_report(
        filename=f"habitaciones_dspa_{datetime.now().strftime('%Y%m%d_%H%M')}.pdf",
        title='Reporte de Gestión de Habitaciones',
        subtitle=' | '.join(filters) if filters else 'Todas las habitaciones',
        generated_by=request.user.get_full_name() or request.user.username,
        sections=[section],
        landscape_mode=False,
    )


@superuser_required
def export_users_pdf(request):
    """Exporta a PDF la lista de usuarios administrativos del hotel."""
    staff_users = User.objects.filter(is_staff=True).order_by('-is_superuser', 'username')
    rows = []
    for u in staff_users:
        last_login = timezone.localtime(u.last_login).strftime('%d/%m/%Y %H:%M') if u.last_login else 'Nunca'
        rows.append([
            u.username,
            u.get_full_name() or 'Sin nombre',
            u.email or '—',
            _get_user_role_display(u),
            last_login,
        ])

    section = {
        'heading': 'Personal Administrativo Autorizado',
        'kpis': [('Total Usuarios Staff', len(rows))],
        'headers': ['Usuario', 'Nombre Completo', 'Correo Electrónico', 'Rol', 'Último Acceso'],
        'rows': rows,
        'col_widths': [1.2, 1.8, 2.2, 1.8, 1.3],
        'empty_message': 'No hay usuarios administrativos registrados.',
    }

    return build_pdf_report(
        filename=f"usuarios_staff_dspa_{datetime.now().strftime('%Y%m%d_%H%M')}.pdf",
        title='Reporte de Usuarios del Sistema',
        subtitle='Personal con acceso al Dashboard Staff',
        generated_by=request.user.get_full_name() or request.user.username,
        sections=[section],
        landscape_mode=True,
    )


@superuser_required
def export_audit_pdf(request):
    """Exporta a PDF el historial de auditoría respetando los filtros aplicados."""
    logs, action_filter, user_filter, date_from, date_to = _get_filtered_audit_logs(request)
    logs = logs[:300]

    rows = []
    for log in logs:
        user_label = (log.user.get_full_name() or log.user.username) if log.user else 'Sistema'
        rows.append([
            timezone.localtime(log.timestamp).strftime('%d/%m/%Y %H:%M:%S'),
            user_label,
            log.get_action_display(),
            log.description,
            log.ip_address or '—',
        ])

    filters = []
    if action_filter:
        filters.append(f"Acción: {dict(AuditLog.ACTION_CHOICES).get(action_filter, action_filter)}")
    if user_filter == 'system':
        filters.append('Usuario: Sistema')
    elif user_filter and user_filter.isdigit():
        u = User.objects.filter(id=int(user_filter)).first()
        if u:
            filters.append(f"Usuario: {u.get_full_name() or u.username}")
    if date_from:
        filters.append(f"Desde: {date_from}")
    if date_to:
        filters.append(f"Hasta: {date_to}")

    section = {
        'heading': 'Registros de Auditoría del Sistema',
        'kpis': [('Registros Incluidos', len(rows))],
        'headers': ['Fecha / Hora', 'Usuario', 'Acción', 'Descripción', 'IP'],
        'rows': rows,
        'col_widths': [1.3, 1.35, 1.65, 3.8, 1.0],
        'empty_message': 'No hay registros de auditoría para los filtros seleccionados.',
    }

    return build_pdf_report(
        filename=f"auditoria_dspa_{datetime.now().strftime('%Y%m%d_%H%M')}.pdf",
        title='Historial de Auditoría del Sistema',
        subtitle=' | '.join(filters) if filters else 'Últimos registros (máx. 300)',
        generated_by=request.user.get_full_name() or request.user.username,
        sections=[section],
        landscape_mode=True,
    )


@staff_required
def export_dashboard_pdf(request):
    """Exporta un reporte ejecutivo completo del módulo activo en el Dashboard."""
    mode = request.GET.get('mode', 'rooms')
    if _is_operador_aqua(request.user):
        mode = 'spa_gym'

    sections = []
    if mode == 'spa_gym':
        services, _, _ = _get_filtered_service_reservations(request)
        pending_svc = ServicePaymentProof.objects.filter(verification_status='pending').order_by('-payment_date')
        pending_rows = [
            [
                f"#{p.service_reservation.id}",
                p.service_reservation.customer.user.get_full_name() or p.service_reservation.customer.user.username,
                p.service_reservation.get_service_category_display(),
                p.service_reservation.service_name,
                f"${p.amount or p.service_reservation.price}",
                timezone.localtime(p.payment_date).strftime('%d/%m/%Y %H:%M'),
            ]
            for p in pending_svc
        ]
        sections.append(_services_section(services))
        sections.append({
            'heading': 'Comprobantes de Servicio Pendientes de Verificación',
            'headers': ['#', 'Cliente', 'Categoría', 'Servicio / Plan', 'Monto', 'Fecha Envío'],
            'rows': pending_rows,
            'col_widths': [0.6, 2.0, 1.1, 2.3, 1.0, 1.4],
            'align_right_cols': [4],
            'empty_message': 'No hay comprobantes de servicio pendientes por verificar.',
        })
        title = 'Reporte Ejecutivo — Módulo Spa & Gym'
        filename = f"dashboard_spagym_dspa_{datetime.now().strftime('%Y%m%d_%H%M')}.pdf"
    else:
        today = date.today()
        reservations, _, _ = _get_filtered_reservations(request)
        pending_pay = PaymentProof.objects.filter(verification_status='pending').order_by('-payment_date')
        events = EventInquiry.objects.all().order_by('-created_at')
        todays_checkins = Reservation.objects.filter(check_in=today, status__in=['confirmed', 'payment_uploaded'])
        todays_checkouts = Reservation.objects.filter(check_out=today, status='confirmed')

        sections.append(_reservations_section(reservations))

        checkin_rows = [
            [
                f"Check-in Hoy",
                r.customer.user.get_full_name() or r.customer.user.username,
                r.customer.id_document,
                f"Hab. {r.room.room_number}" if r.room else '—',
                r.get_status_display(),
            ]
            for r in todays_checkins
        ] + [
            [
                f"Check-out Hoy",
                r.customer.user.get_full_name() or r.customer.user.username,
                r.customer.id_document,
                f"Hab. {r.room.room_number}" if r.room else '—',
                r.get_status_display(),
            ]
            for r in todays_checkouts
        ]
        sections.append({
            'heading': f"Movimientos de Hoy ({today.strftime('%d/%m/%Y')})",
            'headers': ['Movimiento', 'Cliente', 'Documento', 'Habitación', 'Estado'],
            'rows': checkin_rows,
            'col_widths': [1.3, 2.3, 1.4, 1.1, 1.4],
            'empty_message': 'Sin check-ins ni check-outs programados para hoy.',
        })

        pending_rows = [
            [
                f"#{p.reservation.id}",
                p.reservation.customer.user.get_full_name() or p.reservation.customer.user.username,
                f"${p.amount}",
                timezone.localtime(p.payment_date).strftime('%d/%m/%Y %H:%M'),
            ]
            for p in pending_pay
        ]
        sections.append({
            'heading': 'Comprobantes de Pago Pendientes de Verificación',
            'headers': ['Reservación', 'Cliente', 'Monto', 'Fecha de Envío'],
            'rows': pending_rows,
            'col_widths': [1.1, 3.0, 1.2, 1.6],
            'align_right_cols': [2],
            'empty_message': 'No hay comprobantes pendientes de verificación.',
        })

        sections.append(_events_section(events))
        title = 'Reporte Ejecutivo — Dashboard de Habitaciones y Eventos'
        filename = f"dashboard_habitaciones_dspa_{datetime.now().strftime('%Y%m%d_%H%M')}.pdf"

    return build_pdf_report(
        filename=filename,
        title=title,
        subtitle=f"Módulo: {'Spa & Gym' if mode == 'spa_gym' else 'Habitaciones'}",
        generated_by=request.user.get_full_name() or request.user.username,
        sections=sections,
        landscape_mode=True,
    )
