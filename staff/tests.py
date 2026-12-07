import os
import shutil
import sqlite3
import tempfile
from pathlib import Path
from datetime import datetime, date, timedelta
from unittest.mock import patch
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.contrib.auth.models import User, Group
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from core.models import Room
from reservations.models import Customer, Reservation, PaymentProof, ServiceReservation, ServicePaymentProof, EventInquiry
from staff.models import StaffProfile, AuditLog, BackupSettings
from staff.views import log_audit, _get_user_role
from staff.backup_scheduler import check_and_run_scheduled_backup


class StaffFeatureTests(TestCase):
    def setUp(self):
        self.client = Client()

        # Crear grupos de roles
        self.group_super = Group.objects.create(name='Super Administradores')
        self.group_encargado = Group.objects.create(name='Encargados de Reservaciones')
        self.group_recepcionista = Group.objects.create(name='Recepcionistas de Datos')
        self.group_operador = Group.objects.create(name='Operadores Aqua Spa Gym')

        # 1. Superusuario
        self.superuser = User.objects.create_superuser(
            username='admin_test',
            email='admin@test.com',
            password='password123',
            first_name='Admin',
            last_name='Principal'
        )
        self.superuser.groups.add(self.group_super)

        # 2. Encargado de reservaciones
        self.encargado = User.objects.create_user(
            username='encargado_test',
            email='encargado@test.com',
            password='password123',
            first_name='Carlos',
            last_name='Encargado',
            is_staff=True
        )
        self.encargado.groups.add(self.group_encargado)

        # 3. Recepcionista (solo lectura)
        self.recepcionista = User.objects.create_user(
            username='recep_test',
            email='recep@test.com',
            password='password123',
            first_name='Ana',
            last_name='Recepcionista',
            is_staff=True
        )
        self.recepcionista.groups.add(self.group_recepcionista)

        # 4. Operador Aqua Spa Gym
        self.operador = User.objects.create_user(
            username='aqua_test',
            email='aqua@test.com',
            password='password123',
            first_name='Marcos',
            last_name='Operador',
            is_staff=True
        )
        self.operador.groups.add(self.group_operador)

        # 5. Cliente regular (sin permisos de staff)
        self.cliente = User.objects.create_user(
            username='cliente_test',
            email='cliente@test.com',
            password='password123',
            first_name='Pedro',
            last_name='Cliente',
            is_staff=False
        )

        # Directorio temporal de respaldos para pruebas
        self.backup_dir = Path(settings.BASE_DIR) / 'backups'
        self.backup_dir.mkdir(exist_ok=True)
        self._start_time = datetime.now().timestamp()

    def tearDown(self):
        # Limpiar cualquier archivo creado en backups/ durante las pruebas
        if self.backup_dir.exists():
            for f in list(self.backup_dir.glob('db_backup_*.sqlite3')) + list(self.backup_dir.glob('db_pre_restore_*.sqlite3')):
                if 'test' in f.name or (f.stat().st_mtime > getattr(self, '_start_time', 0)):
                    try:
                        f.unlink()
                    except OSError:
                        pass

    # ========================================================
    # 1. PRUEBAS DE SEGURIDAD Y PERMISOS DE ACCESO
    # ========================================================
    def test_anonymous_user_redirected_to_login(self):
        """Usuarios no autenticados deben ser redirigidos al login"""
        urls = [
            reverse('audit_log'),
            reverse('backup_restore'),
            reverse('user_manual'),
        ]
        for url in urls:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn(reverse('login'), response.url)

    def test_regular_customer_denied_access(self):
        """Clientes regulares no deben acceder a ninguna vista de staff"""
        self.client.login(username='cliente_test', password='password123')
        urls = [
            reverse('audit_log'),
            reverse('backup_restore'),
            reverse('user_manual'),
        ]
        for url in urls:
            response = self.client.get(url, follow=True)
            self.assertEqual(response.status_code, 200)
            # Redirigido a dashboard o home con mensaje de error
            messages = [m.message for m in response.context['messages']]
            self.assertTrue(any('permisos' in m.lower() for m in messages))

    def test_staff_non_superusers_cannot_access_audit_or_backup(self):
        """Recepcionistas, encargados y operadores NO pueden acceder a auditoría ni respaldos"""
        non_super_staff = [self.encargado, self.recepcionista, self.operador]
        for user in non_super_staff:
            self.client.login(username=user.username, password='password123')
            # Auditoría
            resp_audit = self.client.get(reverse('audit_log'), follow=True)
            messages = [m.message for m in resp_audit.context['messages']]
            self.assertTrue(any('administrador principal' in m.lower() for m in messages))

            # Respaldo
            resp_backup = self.client.get(reverse('backup_restore'), follow=True)
            messages = [m.message for m in resp_backup.context['messages']]
            self.assertTrue(any('administrador principal' in m.lower() for m in messages))

    # ========================================================
    # 2. PRUEBAS DEL HISTORIAL DE AUDITORÍA
    # ========================================================
    def test_audit_log_creation_and_view(self):
        """El superadministrador puede ver el historial y registrar logs"""
        self.client.login(username='admin_test', password='password123')

        # Crear registros de prueba
        AuditLog.objects.create(
            user=self.superuser,
            action='verify_payment',
            description='Pago #99 verificado para reservación #10',
            ip_address='127.0.0.1'
        )
        AuditLog.objects.create(
            user=self.encargado,
            action='update_status',
            description='Reservación #10 actualizada a confirmada',
            ip_address='127.0.0.1'
        )

        response = self.client.get(reverse('audit_log'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Historial de Auditoría')
        self.assertContains(response, 'Pago #99 verificado')
        self.assertContains(response, 'Reservación #10 actualizada')

    def test_audit_log_filters(self):
        """Filtros por tipo de acción y usuario en el historial"""
        self.client.login(username='admin_test', password='password123')

        AuditLog.objects.create(
            user=self.superuser,
            action='backup_created',
            description='Respaldo creado: db_test.sqlite3',
            ip_address='127.0.0.1'
        )
        AuditLog.objects.create(
            user=self.encargado,
            action='room_update',
            description='Habitación 101 actualizada',
            ip_address='127.0.0.1'
        )

        # Filtrar solo por backup_created
        response_action = self.client.get(reverse('audit_log'), {'action': 'backup_created'})
        self.assertEqual(response_action.status_code, 200)
        self.assertContains(response_action, 'Respaldo creado')
        self.assertNotContains(response_action, 'Habitación 101 actualizada')

        # Filtrar por usuario encargado
        response_user = self.client.get(reverse('audit_log'), {'user': str(self.encargado.id)})
        self.assertEqual(response_user.status_code, 200)
        self.assertContains(response_user, 'Habitación 101 actualizada')
        self.assertNotContains(response_user, 'Respaldo creado')

    # ========================================================
    # 3. PRUEBAS DE RESPALDO Y RESTAURACIÓN DE BASE DE DATOS
    # ========================================================
    def test_backup_creation_and_listing(self):
        """El superadministrador puede crear un respaldo de la base de datos"""
        self.client.login(username='admin_test', password='password123')

        response = self.client.post(reverse('backup_restore'), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Respaldo creado exitosamente')

        # Verificar que se registró en auditoría
        last_log = AuditLog.objects.first()
        self.assertEqual(last_log.action, 'backup_created')
        self.assertEqual(last_log.user, self.superuser)

        # Verificar que aparece en la tabla
        response_list = self.client.get(reverse('backup_restore'))
        self.assertEqual(response_list.status_code, 200)
        self.assertContains(response_list, 'db_backup_')

    def test_backup_download(self):
        """El superadministrador puede descargar un respaldo existente"""
        self.client.login(username='admin_test', password='password123')

        # Crear un archivo ficticio seguro en la carpeta backups
        test_filename = 'db_backup_test_download.sqlite3'
        test_file_path = self.backup_dir / test_filename
        with open(test_file_path, 'w') as f:
            f.write('fake sqlite content for test')

        url = reverse('download_backup', args=[test_filename])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/octet-stream')
        response.close()

        # Limpiar
        if test_file_path.exists():
            test_file_path.unlink()

    def test_backup_delete(self):
        """El superadministrador puede eliminar un respaldo existente"""
        self.client.login(username='admin_test', password='password123')

        test_filename = 'db_backup_test_delete.sqlite3'
        test_file_path = self.backup_dir / test_filename
        with open(test_file_path, 'w') as f:
            f.write('dummy')

        url = reverse('delete_backup', args=[test_filename])
        response = self.client.post(url, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'eliminado exitosamente')
        self.assertFalse(test_file_path.exists())

        # Verificar que se registró en auditoría
        last_log = AuditLog.objects.first()
        self.assertEqual(last_log.action, 'backup_deleted')

    # ========================================================
    # 4. PRUEBAS DEL MANUAL DE USO SEGÚN ROL
    # ========================================================
    def test_user_manual_content_for_super_admin(self):
        """Super Admin ve secciones de Usuarios, Auditoría y Respaldos en el manual"""
        self.client.login(username='admin_test', password='password123')
        response = self.client.get(reverse('user_manual'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Tu rol: Super Administrador')
        self.assertContains(response, 'Gestión de Usuarios')
        self.assertContains(response, 'Historial de Auditoría')
        self.assertContains(response, 'Respaldo y Restauración de Base de Datos')

    def test_user_manual_content_for_encargado(self):
        """Encargado ve reservaciones y pagos, pero NO gestión de usuarios ni auditoría"""
        self.client.login(username='encargado_test', password='password123')
        response = self.client.get(reverse('user_manual'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Tu rol: Encargado de Reservaciones')
        self.assertContains(response, 'Gestión de Reservaciones')
        self.assertContains(response, 'Verificación de Comprobantes de Pago')
        self.assertNotContains(response, 'Gestión de Usuarios')
        self.assertNotContains(response, 'Historial de Auditoría')
        self.assertNotContains(response, 'Respaldo y Restauración de Base de Datos')

    def test_user_manual_content_for_recepcionista(self):
        """Recepcionista ve la advertencia de solo lectura y NO ve gestión de usuarios"""
        self.client.login(username='recep_test', password='password123')
        response = self.client.get(reverse('user_manual'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Tu rol: Recepcionista de Datos')
        self.assertContains(response, 'Solo puede visualizar las reservaciones')
        self.assertNotContains(response, 'Gestión de Usuarios')
        self.assertNotContains(response, 'Historial de Auditoría')

    def test_user_manual_content_for_operador_aqua(self):
        """Operador Aqua ve módulo Spa & Gym y NO ve Habitaciones ni Usuarios"""
        self.client.login(username='aqua_test', password='password123')
        response = self.client.get(reverse('user_manual'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Tu rol: Operador Aqua Spa Gym')
        self.assertContains(response, 'Panel de Control - Spa & Gym')
        self.assertContains(response, 'Reservaciones de Spa & Gym')
        self.assertNotContains(response, 'Gestión de Habitaciones')
        self.assertNotContains(response, 'Gestión de Usuarios')

    # ========================================================
    # 5. PRUEBAS DE RESPALDO PROGRAMADO Y CARGA DE ARCHIVO BD
    # ========================================================
    def test_backup_schedule_preset_and_custom(self):
        """Super Admin puede activar y elegir cada cuánto tiempo hacer respaldos automáticos"""
        self.client.login(username='admin_test', password='password123')

        # Guardar intervalo predefinido (Cada 6 horas = 360 min)
        resp_preset = self.client.post(reverse('update_backup_schedule'), {
            'is_enabled': 'on',
            'preset_interval': '360',
        }, follow=True)
        self.assertEqual(resp_preset.status_code, 200)
        self.assertContains(resp_preset, 'Programación guardada')

        cfg = BackupSettings.objects.first()
        self.assertTrue(cfg.is_enabled)
        self.assertEqual(cfg.interval_minutes, 360)

        # Guardar intervalo personalizado (2 días = 2880 min)
        resp_custom = self.client.post(reverse('update_backup_schedule'), {
            'is_enabled': 'on',
            'preset_interval': 'custom',
            'custom_value': '2',
            'custom_unit': 'days',
        }, follow=True)
        self.assertEqual(resp_custom.status_code, 200)
        cfg.refresh_from_db()
        self.assertEqual(cfg.interval_minutes, 2880)

        last_log = AuditLog.objects.first()
        self.assertEqual(last_log.action, 'backup_schedule_updated')

    def test_scheduled_backup_runs_when_due(self):
        """El programador crea el respaldo automático solo cuando está activo y vence el intervalo"""
        cfg = BackupSettings.objects.create(is_enabled=False, interval_minutes=60)
        self.assertIsNone(check_and_run_scheduled_backup())

        # Activar sin último respaldo previo -> debe ejecutarse de inmediato
        cfg.is_enabled = True
        cfg.save()
        created_name = check_and_run_scheduled_backup()
        self.assertIsNotNone(created_name)
        self.assertTrue(created_name.startswith('db_backup_auto_'))
        self.assertTrue((self.backup_dir / created_name).exists())

        # Si se llama inmediatamente de nuevo, no debe duplicar antes de tiempo
        self.assertIsNone(check_and_run_scheduled_backup())

        # Simular que ya pasó el intervalo de 60 minutos
        cfg.refresh_from_db()
        cfg.last_auto_backup = timezone.now() - timedelta(minutes=65)
        cfg.save()
        second_name = check_and_run_scheduled_backup()
        self.assertIsNotNone(second_name)
        self.assertTrue((self.backup_dir / second_name).exists())

        last_log = AuditLog.objects.filter(action='backup_auto').first()
        self.assertIsNotNone(last_log)

    def test_upload_valid_sqlite_backup_file(self):
        """Super Admin puede subir un archivo .sqlite3 válido y verlo listado como Importado"""
        self.client.login(username='admin_test', password='password123')

        fd, tmp_name = tempfile.mkstemp(suffix='.sqlite3')
        os.close(fd)
        try:
            conn = sqlite3.connect(tmp_name)
            conn.execute('CREATE TABLE test_table (id INTEGER PRIMARY KEY, name TEXT)')
            conn.execute("INSERT INTO test_table (name) VALUES ('dspa')")
            conn.commit()
            conn.close()

            with open(tmp_name, 'rb') as f:
                uploaded = SimpleUploadedFile('respaldo_descargado.sqlite3', f.read(), content_type='application/octet-stream')

            resp = self.client.post(reverse('upload_backup'), {'backup_file': uploaded}, follow=True)
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, 'agregado exitosamente')
            self.assertContains(resp, 'db_backup_upload_')
            self.assertContains(resp, 'Importado')

            last_log = AuditLog.objects.first()
            self.assertEqual(last_log.action, 'backup_uploaded')
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    def test_upload_invalid_backup_file_rejected(self):
        """Rechaza archivos que no sean SQLite 3 válidos o tengan extensión incorrecta"""
        self.client.login(username='admin_test', password='password123')

        fake_sqlite = SimpleUploadedFile('falso.sqlite3', b'esto no es una base de datos sqlite', content_type='application/octet-stream')
        resp_fake = self.client.post(reverse('upload_backup'), {'backup_file': fake_sqlite}, follow=True)
        self.assertEqual(resp_fake.status_code, 200)
        self.assertContains(resp_fake, 'no es una base de datos SQLite 3 válida')

        wrong_ext = SimpleUploadedFile('archivo.txt', b'SQLite format 3\x00texto', content_type='text/plain')
        resp_ext = self.client.post(reverse('upload_backup'), {'backup_file': wrong_ext}, follow=True)
        self.assertEqual(resp_ext.status_code, 200)
        self.assertContains(resp_ext, 'Formato no válido')

    def test_non_superuser_blocked_from_schedule_and_upload(self):
        """Usuarios no superadministradores no pueden programar respaldos ni subir archivos"""
        self.client.login(username='encargado_test', password='password123')

        resp_sched = self.client.post(reverse('update_backup_schedule'), {'is_enabled': 'on', 'preset_interval': '60'}, follow=True)
        self.assertTrue(any('administrador principal' in m.message.lower() for m in resp_sched.context['messages']))

        fake_file = SimpleUploadedFile('test.sqlite3', b'dummy', content_type='application/octet-stream')
        resp_up = self.client.post(reverse('upload_backup'), {'backup_file': fake_file}, follow=True)
        self.assertTrue(any('administrador principal' in m.message.lower() for m in resp_up.context['messages']))

    # ========================================================
    # 6. PRUEBA INTEGRAL DE LOS 23 TIPOS DE ACCIÓN DE AUDITORÍA
    # ========================================================
    def test_all_audit_action_types_work_including_payment_rejection(self):
        """Verifica que todas las acciones reales (incluyendo rechazar pagos) se registran y filtran en auditoría"""
        temp_media = tempfile.mkdtemp()
        try:
            with override_settings(MEDIA_ROOT=temp_media):
                customer = Customer.objects.create(
                    user=self.cliente,
                    phone='0414-0000000',
                    address='Lechería',
                    id_document='V-12345678',
                    birth_date=date(1990, 1, 1),
                )
                room = Room.objects.create(
                    room_type='deluxe',
                    room_number='999',
                    floor=1,
                    description='Habitación prueba',
                    detailed_description='Detalle prueba',
                    price_per_night=110,
                )
                res_verify = Reservation.objects.create(
                    customer=customer, service_type='room', room=room,
                    check_in=date.today(), check_out=date.today() + timedelta(days=1),
                    total_price=110, status='payment_uploaded',
                )
                pay_verify = PaymentProof.objects.create(
                    reservation=res_verify, amount=110,
                    proof_image=SimpleUploadedFile('v.jpg', b'img', content_type='image/jpeg'),
                )
                res_reject = Reservation.objects.create(
                    customer=customer, service_type='room', room=room,
                    check_in=date.today() + timedelta(days=2), check_out=date.today() + timedelta(days=3),
                    total_price=110, status='payment_uploaded',
                )
                pay_reject = PaymentProof.objects.create(
                    reservation=res_reject, amount=110,
                    proof_image=SimpleUploadedFile('r.jpg', b'img', content_type='image/jpeg'),
                )

                svc_verify = ServiceReservation.objects.create(
                    customer=customer, service_category='spa', service_name='Masaje',
                    price=30, preferred_date=date.today(), status='payment_uploaded',
                )
                svc_pay_verify = ServicePaymentProof.objects.create(
                    service_reservation=svc_verify, amount=30,
                    proof_image=SimpleUploadedFile('sv.jpg', b'img', content_type='image/jpeg'),
                )
                svc_reject = ServiceReservation.objects.create(
                    customer=customer, service_category='gym', service_name='Mensualidad',
                    price=65, preferred_date=date.today(), status='payment_uploaded',
                )
                svc_pay_reject = ServicePaymentProof.objects.create(
                    service_reservation=svc_reject, amount=65,
                    proof_image=SimpleUploadedFile('sr.jpg', b'img', content_type='image/jpeg'),
                )

                # 1-2. login & logout
                self.client.login(username='admin_test', password='password123')
                self.client.post(reverse('logout'))
                self.client.login(username='admin_test', password='password123')

                # 3-6. verify_payment, reject_payment, service_verify, service_reject (simulando fallo SMTP)
                with patch('django.core.mail.EmailMultiAlternatives.send', side_effect=OSError('SMTP offline')):
                    r1 = self.client.post(reverse('verify_payment', args=[pay_verify.id]), {'action': 'verify', 'staff_notes': 'OK'})
                    self.assertEqual(r1.status_code, 302)
                    r2 = self.client.post(reverse('verify_payment', args=[pay_reject.id]), {'action': 'reject', 'staff_notes': 'Comprobante ilegible'})
                    self.assertEqual(r2.status_code, 302)
                    r3 = self.client.post(reverse('verify_service_payment', args=[svc_pay_verify.id]), {'action': 'verify', 'staff_notes': 'OK'})
                    self.assertEqual(r3.status_code, 302)
                    r4 = self.client.post(reverse('verify_service_payment', args=[svc_pay_reject.id]), {'action': 'reject', 'staff_notes': 'Monto errado'})
                    self.assertEqual(r4.status_code, 302)

                pay_reject.refresh_from_db()
                res_reject.refresh_from_db()
                self.assertEqual(pay_reject.verification_status, 'rejected')
                self.assertEqual(res_reject.status, 'pending')

                verify_log = AuditLog.objects.filter(action='verify_payment').first()
                reject_log = AuditLog.objects.filter(action='reject_payment').first()
                svc_verify_log = AuditLog.objects.filter(action='service_verify').first()
                svc_reject_log = AuditLog.objects.filter(action='service_reject').first()
                self.assertIn('Pago confirmado del cliente Pedro Cliente', verify_log.description)
                self.assertNotIn('#', verify_log.description)
                self.assertIn('Pago rechazado del cliente Pedro Cliente', reject_log.description)
                self.assertNotIn('#', reject_log.description)
                self.assertIn('Pago confirmado del cliente Pedro Cliente', svc_verify_log.description)
                self.assertIn('Pago rechazado del cliente Pedro Cliente', svc_reject_log.description)

                # 7-8. update_status & delete_reservation
                self.client.post(reverse('update_reservation_status', args=[res_verify.id]), {'status': 'completed'})
                self.client.post(reverse('delete_reservation', args=[res_reject.id]))

                # 9-10. service_status & service_delete
                self.client.post(reverse('update_service_status', args=[svc_verify.id]), {'status': 'completed'})
                self.client.post(reverse('delete_service_reservation', args=[svc_reject.id]))

                # 11. room_update
                self.client.post(reverse('room_management'), {'room_id': room.id, 'status': 'maintenance', 'sales_channel': 'puerta'})

                # 12-14. create_user, edit_user, delete_user
                self.client.post(reverse('create_user'), {
                    'username': 'nuevo_staff', 'password': 'password123',
                    'first_name': 'Nuevo', 'last_name': 'Staff', 'email': 'nuevo@test.com', 'role': 'recepcionista',
                })
                created_u = User.objects.get(username='nuevo_staff')
                self.client.post(reverse('edit_user', args=[created_u.id]), {
                    'first_name': 'Editado', 'last_name': 'Staff', 'email': 'nuevo@test.com', 'role': 'encargado_reservas',
                })
                self.client.post(reverse('delete_user', args=[created_u.id]))

                # 15-17. event_created, event_read, event_deleted
                self.client.post(reverse('create_event_inquiry_staff'), {
                    'name': 'Evento Test', 'email': 'ev@test.com', 'phone': '0414-123',
                    'event_type': 'wedding', 'salon_preference': 'vip',
                    'estimated_guests': '50', 'preferred_date': date.today().strftime('%Y-%m-%d'), 'message': 'Prueba',
                })
                inq = EventInquiry.objects.first()
                self.client.post(reverse('mark_event_read', args=[inq.id]), {'action': 'respond'})
                self.client.post(reverse('delete_event_inquiry', args=[inq.id]))

                # 18-23. backup_created, backup_schedule_updated, backup_auto, backup_uploaded, backup_restored, backup_deleted
                self.client.post(reverse('backup_restore'))
                self.client.post(reverse('update_backup_schedule'), {'is_enabled': 'on', 'preset_interval': '60'})
                auto_name = check_and_run_scheduled_backup()
                self.assertIsNotNone(auto_name)

                fd, tmp_db = tempfile.mkstemp(suffix='.sqlite3')
                os.close(fd)
                conn = sqlite3.connect(tmp_db)
                conn.execute('CREATE TABLE t (id INTEGER PRIMARY KEY)')
                conn.close()
                with open(tmp_db, 'rb') as f:
                    self.client.post(reverse('upload_backup'), {
                        'backup_file': SimpleUploadedFile('subido.sqlite3', f.read(), content_type='application/octet-stream'),
                    })
                os.unlink(tmp_db)

                self.client.post(reverse('restore_database'), {'filename': auto_name})
                self.client.post(reverse('delete_backup', args=[auto_name]))

                # Verificar que TODOS los códigos de ACTION_CHOICES se registraron, ninguno tiene #id y se filtran en /staff/audit/
                recorded = set(AuditLog.objects.values_list('action', flat=True))
                expected = {code for code, _ in AuditLog.ACTION_CHOICES}
                self.assertEqual(expected - recorded, set(), f"Faltaron acciones en auditoría: {expected - recorded}")

                for entry in AuditLog.objects.all():
                    self.assertNotIn('#', entry.description, f"Descripción con ID técnico: {entry.description}")

                del_res_log = AuditLog.objects.filter(action='delete_reservation').first()
                del_svc_log = AuditLog.objects.filter(action='service_delete').first()
                upd_res_log = AuditLog.objects.filter(action='update_status').first()
                upd_svc_log = AuditLog.objects.filter(action='service_status').first()
                self.assertIn('Pedro Cliente', del_res_log.description)
                self.assertIn('Habitación 999', del_res_log.description)
                self.assertIn('Pedro Cliente', del_svc_log.description)
                self.assertIn('Pedro Cliente', upd_res_log.description)
                self.assertIn('Pedro Cliente', upd_svc_log.description)

                for action_code, action_label in AuditLog.ACTION_CHOICES:
                    resp = self.client.get(reverse('audit_log'), {'action': action_code})
                    self.assertEqual(resp.status_code, 200)
                    self.assertContains(resp, action_label)
        finally:
            shutil.rmtree(temp_media, ignore_errors=True)

    # ========================================================
    # 7. PRUEBAS DE EXPORTACIÓN A PDF CON LOGO DEL HOTEL
    # ========================================================
    def test_superuser_can_export_all_dashboard_pdfs(self):
        """Super Admin puede descargar todos los reportes PDF válidos y ver los botones en pantalla"""
        customer = Customer.objects.create(
            user=self.cliente,
            phone='0414-1112233',
            address='Av. Principal, Lechería',
            id_document='V-19888777',
            birth_date=date(1992, 4, 12),
        )
        room = Room.objects.create(
            room_type='doble',
            room_number='205',
            floor=2,
            description='Doble PDF',
            detailed_description='Detalle Doble PDF',
            price_per_night=110,
        )
        Reservation.objects.create(
            customer=customer, service_type='room', room=room,
            check_in=date.today(), check_out=date.today() + timedelta(days=2),
            total_price=220, status='confirmed',
        )
        ServiceReservation.objects.create(
            customer=customer, service_category='spa', service_name='Masaje Relajante',
            price=30, preferred_date=date.today(), status='confirmed',
        )
        EventInquiry.objects.create(
            name='Empresa PDF', email='emp@test.com', phone='0424-0001122',
            event_type='corporate', salon_preference='vip', estimated_guests=40,
            preferred_date=date.today(), message='Prueba PDF & Spa <test>',
        )
        AuditLog.objects.create(
            user=self.superuser, action='backup_created',
            description='Respaldo <test> & verificación', ip_address='127.0.0.1',
        )

        self.client.login(username='admin_test', password='password123')

        # Verificar presencia de botones en vistas
        for page_url, expected_pdf_url in [
            (reverse('staff_dashboard'), reverse('export_dashboard_pdf')),
            (reverse('staff_dashboard'), reverse('export_reservations_pdf')),
            (reverse('staff_dashboard'), reverse('export_events_pdf')),
            (f"{reverse('staff_dashboard')}?mode=spa_gym", reverse('export_services_pdf')),
            (reverse('audit_log'), reverse('export_audit_pdf')),
            (reverse('room_management'), reverse('export_rooms_pdf')),
            (reverse('user_management'), reverse('export_users_pdf')),
        ]:
            page_resp = self.client.get(page_url)
            self.assertEqual(page_resp.status_code, 200)
            self.assertContains(page_resp, expected_pdf_url)

        # Verificar que todos los endpoints devuelven PDFs válidos
        pdf_urls = [
            f"{reverse('export_dashboard_pdf')}?mode=rooms",
            f"{reverse('export_dashboard_pdf')}?mode=spa_gym",
            f"{reverse('export_reservations_pdf')}?status=confirmed",
            f"{reverse('export_services_pdf')}?svc_cat=spa",
            reverse('export_events_pdf'),
            f"{reverse('export_rooms_pdf')}?floor=2",
            reverse('export_users_pdf'),
            f"{reverse('export_audit_pdf')}?action=backup_created",
        ]
        for url in pdf_urls:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, f"Fallo en {url}")
            self.assertEqual(resp['Content-Type'], 'application/pdf')
            self.assertIn('.pdf', resp['Content-Disposition'])
            self.assertTrue(resp.content.startswith(b'%PDF-'), f"Contenido inválido en {url}")
            self.assertGreater(len(resp.content), 1500)

    def test_pdf_export_role_permissions(self):
        """Operador Aqua no puede exportar habitaciones/eventos y solo Super Admin exporta auditoría/usuarios"""
        self.client.login(username='aqua_test', password='password123')
        for blocked_url in [
            reverse('export_reservations_pdf'),
            reverse('export_events_pdf'),
            reverse('export_rooms_pdf'),
            reverse('export_audit_pdf'),
            reverse('export_users_pdf'),
        ]:
            resp = self.client.get(blocked_url)
            self.assertEqual(resp.status_code, 302, f"Operador Aqua no debería acceder a {blocked_url}")

        # Operador Aqua sí puede exportar servicios y su dashboard Spa & Gym
        self.assertEqual(self.client.get(reverse('export_services_pdf')).status_code, 200)
        self.assertEqual(self.client.get(reverse('export_dashboard_pdf')).status_code, 200)

        # Recepcionista puede exportar reportes de consulta pero no auditoría ni usuarios
        self.client.login(username='recep_test', password='password123')
        self.assertEqual(self.client.get(reverse('export_reservations_pdf')).status_code, 200)
        self.assertEqual(self.client.get(reverse('export_rooms_pdf')).status_code, 200)
        self.assertEqual(self.client.get(reverse('export_audit_pdf')).status_code, 302)
        self.assertEqual(self.client.get(reverse('export_users_pdf')).status_code, 302)
