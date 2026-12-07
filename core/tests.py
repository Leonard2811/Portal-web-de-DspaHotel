from datetime import date
from django.test import TestCase, Client
from django.urls import reverse
from django.contrib.auth.models import User
from reservations.models import Customer
from staff.models import StaffProfile


class ClientProfileTests(TestCase):
    def setUp(self):
        self.client = Client()

        # Cliente regular con perfil completo
        self.customer_user = User.objects.create_user(
            username='cliente_perfil',
            password='password123',
            first_name='María',
            last_name='Gómez',
            email='maria@example.com',
            is_staff=False,
        )
        self.customer = Customer.objects.create(
            user=self.customer_user,
            id_document='V-20123456',
            phone='+58 414-1112233',
            birth_date=date(1995, 5, 10),
            address='Av. Principal, Lechería',
        )

        # Cliente registrado sin Customer creado todavía
        self.incomplete_user = User.objects.create_user(
            username='cliente_nuevo',
            password='password123',
            first_name='Luis',
            last_name='Pérez',
            email='luis@example.com',
            is_staff=False,
        )

        # Staff del hotel (is_staff)
        self.staff_user = User.objects.create_user(
            username='staff_hotel',
            password='password123',
            first_name='Carlos',
            last_name='Staff',
            email='staff@dspahotel.com',
            is_staff=True,
        )

        # Superusuario del hotel
        self.superuser = User.objects.create_superuser(
            username='admin_hotel',
            password='password123',
            email='admin@dspahotel.com',
        )

        # Usuario con StaffProfile (aunque is_staff=False)
        self.profile_staff_user = User.objects.create_user(
            username='perfil_staff',
            password='password123',
            first_name='Ana',
            last_name='Operadora',
            email='ana@dspahotel.com',
            is_staff=False,
        )
        StaffProfile.objects.create(
            user=self.profile_staff_user,
            position='Recepcionista',
            department='Recepción',
            phone='0424-0000000',
        )

    def test_anonymous_redirected_to_login(self):
        response = self.client.get(reverse('client_profile'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_client_sees_profile_button_in_navbar_and_my_reservations(self):
        self.client.login(username='cliente_perfil', password='password123')

        home_resp = self.client.get(reverse('home'))
        self.assertEqual(home_resp.status_code, 200)
        self.assertContains(home_resp, reverse('client_profile'))
        self.assertContains(home_resp, 'Mi Perfil')

        my_res_resp = self.client.get(reverse('my_reservations'))
        self.assertEqual(my_res_resp.status_code, 200)
        self.assertContains(my_res_resp, reverse('client_profile'))

    def test_staff_does_not_see_profile_button_and_cannot_access(self):
        for user in [self.staff_user, self.superuser, self.profile_staff_user]:
            self.client.login(username=user.username, password='password123')

            home_resp = self.client.get(reverse('home'))
            self.assertEqual(home_resp.status_code, 200)
            self.assertNotContains(home_resp, reverse('client_profile'))

            my_res_resp = self.client.get(reverse('my_reservations'))
            self.assertEqual(my_res_resp.status_code, 200)
            self.assertNotContains(my_res_resp, reverse('client_profile'))

            profile_resp = self.client.get(reverse('client_profile'))
            self.assertEqual(profile_resp.status_code, 302)
            self.assertEqual(profile_resp.url, reverse('staff_dashboard'))

            post_resp = self.client.post(reverse('client_profile'), {
                'first_name': 'Hack',
                'last_name': 'Staff',
                'email': 'hack@example.com',
                'id_document': 'V-99999999',
                'phone': '0414-9999999',
                'birth_date': '1990-01-01',
                'address': 'Test',
            })
            self.assertEqual(post_resp.status_code, 302)
            self.assertEqual(post_resp.url, reverse('staff_dashboard'))

    def test_client_can_view_and_update_profile(self):
        self.client.login(username='cliente_perfil', password='password123')

        get_resp = self.client.get(reverse('client_profile'))
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, 'María')
        self.assertContains(get_resp, 'V-20123456')

        post_resp = self.client.post(reverse('client_profile'), {
            'first_name': 'María Elena',
            'last_name': 'Gómez Rivas',
            'email': 'maria.elena@example.com',
            'id_document': 'V-20999888',
            'phone': '+58 424-7778899',
            'birth_date': '1994-08-22',
            'address': 'Av. Américo Vespucio, Lechería',
        }, follow=True)

        self.assertEqual(post_resp.status_code, 200)
        self.assertContains(post_resp, 'Perfil actualizado exitosamente.')

        self.customer_user.refresh_from_db()
        self.customer.refresh_from_db()
        self.assertEqual(self.customer_user.first_name, 'María Elena')
        self.assertEqual(self.customer_user.last_name, 'Gómez Rivas')
        self.assertEqual(self.customer_user.email, 'maria.elena@example.com')
        self.assertEqual(self.customer.id_document, 'V-20999888')
        self.assertEqual(self.customer.phone, '+58 424-7778899')
        self.assertEqual(self.customer.birth_date, date(1994, 8, 22))
        self.assertEqual(self.customer.address, 'Av. Américo Vespucio, Lechería')

    def test_client_without_customer_record_can_create_on_profile_save(self):
        self.client.login(username='cliente_nuevo', password='password123')

        post_resp = self.client.post(reverse('client_profile'), {
            'first_name': 'Luis',
            'last_name': 'Pérez',
            'email': 'luis@example.com',
            'id_document': 'V-18555444',
            'phone': '+58 412-3334455',
            'birth_date': '1992-03-15',
            'address': 'Calle Bolívar, Barcelona',
        }, follow=True)

        self.assertEqual(post_resp.status_code, 200)
        self.assertContains(post_resp, 'Perfil actualizado exitosamente.')
        created = Customer.objects.get(user=self.incomplete_user)
        self.assertEqual(created.id_document, 'V-18555444')
        self.assertEqual(created.phone, '+58 412-3334455')

    def test_client_profile_validation_rejects_invalid_data(self):
        self.client.login(username='cliente_perfil', password='password123')

        post_resp = self.client.post(reverse('client_profile'), {
            'first_name': '',
            'last_name': 'Gómez',
            'email': 'correo-invalido',
            'id_document': '',
            'phone': '',
            'birth_date': 'fecha-mala',
            'address': '',
        })
        self.assertEqual(post_resp.status_code, 200)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.id_document, 'V-20123456')
