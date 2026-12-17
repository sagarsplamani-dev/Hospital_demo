import hashlib
import hmac
import json
import os
from io import StringIO
from datetime import datetime, time
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from cryptography.fernet import Fernet
import base64
import hashlib
import pyotp
from django.conf import settings

from .models import (
    Department, Doctor, DoctorAvailability, Patient, Appointment, QueueEntry, WhatsAppMessage,
    WhatsAppConversation, Consultation,
    Bed, Admission, LabTest, LabOrder, InsuranceProvider, InsurancePolicy,
    InsuranceClaim, AIInsight, PlatformAlert, PatientConsent, UserSecurity,
    NurseShift,
)
from .automation import process_whatsapp_automation
from .scheduling import available_slots
from .whatsapp import send_whatsapp_message


class CareFlowWorkflowTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(username='staff', password='StrongPass123!', email='staff@example.com')
        self.department = Department.objects.create(name='Cardiology')
        self.doctor = Doctor.objects.create(
            user=self.user, department=self.department, specialization='Cardiologist',
            consultation_fee=Decimal('750.00'),
        )
        self.patient = Patient.objects.create(
            patient_code='PAT-TEST-001', full_name='Test Patient',
            date_of_birth='1990-01-01', gender='Other', phone='9999999999',
        )

    def post_whatsapp(self, message_id, text, sender='9999999999'):
        body = json.dumps({
            'entry': [{
                'changes': [{
                    'value': {'messages': [{
                        'from': sender, 'id': message_id, 'type': 'text', 'text': {'body': text},
                    }]},
                }],
            }],
        }).encode()
        signature = 'sha256=' + hmac.new(b'test-app-secret', body, hashlib.sha256).hexdigest()
        with patch.dict(os.environ, {'WHATSAPP_APP_SECRET': 'test-app-secret'}):
            return self.client.post(
                reverse('whatsapp_webhook'), data=body, content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256=signature,
            )

    def test_login_and_dashboard(self):
        self.assertTrue(self.client.login(username='staff', password='StrongPass123!'))
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Staff workspace')

    def test_booking_creates_queue_and_whatsapp_outbox(self):
        self.client.login(username='staff', password='StrongPass123!')
        scheduled = timezone.now().replace(second=0, microsecond=0) + timezone.timedelta(days=1)
        response = self.client.post(reverse('appointment_book'), {
            'patient': self.patient.pk,
            'doctor': self.doctor.pk,
            'scheduled_at': timezone.localtime(scheduled).strftime('%Y-%m-%dT%H:%M'),
            'reason': 'Chest pain',
        })
        self.assertEqual(Appointment.objects.count(), 1)
        appointment = Appointment.objects.get()
        self.assertEqual(QueueEntry.objects.filter(appointment=appointment).count(), 1)
        self.assertEqual(WhatsAppMessage.objects.count(), 1)
        self.assertRedirects(response, reverse('appointment_detail', kwargs={'pk': appointment.pk}))

    def test_duplicate_slot_is_rejected(self):
        scheduled = timezone.now().replace(second=0, microsecond=0) + timezone.timedelta(days=1)
        Appointment.objects.create(patient=self.patient, doctor=self.doctor,
                                   scheduled_at=scheduled, token_number=1)
        self.client.login(username='staff', password='StrongPass123!')
        response = self.client.post(reverse('appointment_book'), {
            'patient': self.patient.pk,
            'doctor': self.doctor.pk,
            'scheduled_at': timezone.localtime(scheduled).strftime('%Y-%m-%dT%H:%M'),
        })
        self.assertContains(response, 'This slot is already booked.')
        self.assertEqual(Appointment.objects.count(), 1)

    def test_whatsapp_booking_creates_patient_appointment_and_captures_reminder_consent(self):
        date = (timezone.localdate() + timezone.timedelta(days=2)).isoformat()
        messages = [
            ('wa-1', 'BOOK'),
            ('wa-2', '1'),
            ('wa-3', '1'),
            ('wa-4', date),
            ('wa-5', '14:30'),
            ('wa-6', 'Alex Doe | 1995-05-10 | Other'),
            ('wa-7', 'YES'),
        ]
        for message_id, text in messages:
            response = self.post_whatsapp(message_id, text, sender='919876543210')
            self.assertEqual(response.status_code, 200)
        self.assertEqual(Appointment.objects.count(), 1)
        appointment = Appointment.objects.get()
        patient = appointment.patient
        self.assertEqual(patient.full_name, 'Alex Doe')
        self.assertEqual(patient.phone, '919876543210')
        self.assertEqual(appointment.reason, 'Booked via WhatsApp')
        self.assertTrue(PatientConsent.objects.filter(
            patient=patient, consent_type='whatsapp_notifications', granted=True,
        ).exists())
        self.assertEqual(WhatsAppMessage.objects.filter(
            appointment=appointment, dedupe_key__contains=':reminder-',
        ).count(), 2)
        self.assertEqual(WhatsAppConversation.objects.get().state, 'done')

    def test_whatsapp_booking_offers_configured_doctor_slots(self):
        day = timezone.localdate() + timezone.timedelta(days=1)
        while day.weekday() != 0:
            day += timezone.timedelta(days=1)
        DoctorAvailability.objects.create(
            doctor=self.doctor, weekday=day.weekday(),
            starts_at=time(9), ends_at=time(10), slot_minutes=30,
        )
        for message_id, text in (
            ('slot-1', 'BOOK'), ('slot-2', '1'), ('slot-3', '1'), ('slot-4', day.isoformat()),
        ):
            self.post_whatsapp(message_id, text)
        conversation = WhatsAppConversation.objects.get()
        last_reply = conversation.messages.filter(direction='outbound').latest('created_at')
        self.assertIn('09:00', last_reply.body)
        self.assertIn('09:30', last_reply.body)
        self.post_whatsapp('slot-5', '1')
        appointment = Appointment.objects.get()
        self.assertEqual(timezone.localtime(appointment.scheduled_at).time(), time(9))

    def test_whatsapp_webhook_authentication_and_duplicate_delivery(self):
        body = json.dumps({
            'entry': [{'changes': [{'value': {'messages': [{
                'from': '9999999999', 'id': 'duplicate-message', 'type': 'text', 'text': {'body': 'BOOK'},
            }]}}]}],
        }).encode()
        signature = 'sha256=' + hmac.new(b'test-app-secret', body, hashlib.sha256).hexdigest()
        with patch.dict(os.environ, {
            'WHATSAPP_APP_SECRET': 'test-app-secret', 'WHATSAPP_VERIFY_TOKEN': 'clinic-verify',
        }):
            verification = self.client.get(reverse('whatsapp_webhook'), {
                'hub.mode': 'subscribe', 'hub.verify_token': 'clinic-verify', 'hub.challenge': 'challenge-123',
            })
            self.assertEqual(verification.content, b'challenge-123')
            invalid = self.client.post(
                reverse('whatsapp_webhook'), data=body, content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256='sha256=invalid',
            )
            self.assertEqual(invalid.status_code, 403)
            for _ in range(2):
                response = self.client.post(
                    reverse('whatsapp_webhook'), data=body, content_type='application/json',
                    HTTP_X_HUB_SIGNATURE_256=signature,
                )
                self.assertEqual(response.status_code, 200)
        self.assertEqual(WhatsAppMessage.objects.filter(message_id='duplicate-message').count(), 1)
        self.assertEqual(WhatsAppMessage.objects.filter(direction='outbound').count(), 1)

    def test_whatsapp_sender_dispatches_text_and_template_payloads(self):
        template = WhatsAppMessage.objects.create(
            recipient='919999999999', template_name='appointment_reminder_24h',
            payload={'parameters': ['Patient', 'Dr. Sharma', '18 Dec 2026', '09:00']},
        )
        text = WhatsAppMessage.objects.create(recipient='919999999999', template_name='', body='Please reply YES.')
        template_response = type('Response', (), {
            'raise_for_status': lambda self: None,
            'json': lambda self: {'messages': [{'id': 'wamid.template'}]},
        })()
        text_response = type('Response', (), {
            'raise_for_status': lambda self: None,
            'json': lambda self: {'messages': [{'id': 'wamid.text'}]},
        })()
        with patch.dict(os.environ, {
            'WHATSAPP_ACCESS_TOKEN': 'test-token',
            'WHATSAPP_PHONE_NUMBER_ID': 'test-phone-id',
        }):
            with patch('core.whatsapp.requests.post', side_effect=[template_response, text_response]) as post:
                send_whatsapp_message(template)
                send_whatsapp_message(text)
        template_payload = post.call_args_list[0].kwargs['json']
        text_payload = post.call_args_list[1].kwargs['json']
        self.assertEqual(template_payload['type'], 'template')
        self.assertEqual(template_payload['template']['name'], 'appointment_reminder_24h')
        self.assertEqual(text_payload['type'], 'text')
        template.refresh_from_db()
        text.refresh_from_db()
        self.assertEqual(template.status, 'sent')
        self.assertEqual(template.message_id, 'wamid.template')
        self.assertEqual(text.status, 'sent')
        self.assertEqual(text.message_id, 'wamid.text')

    def test_appointment_reminders_are_scheduled_idempotently(self):
        PatientConsent.objects.create(
            patient=self.patient, consent_type='whatsapp_notifications', granted=True,
        )
        appointment = Appointment.objects.create(
            patient=self.patient, doctor=self.doctor,
            scheduled_at=timezone.now() + timezone.timedelta(hours=30), token_number=1,
        )
        first = process_whatsapp_automation()
        second = process_whatsapp_automation()
        self.assertEqual(first['queued'], 2)
        self.assertEqual(second['queued'], 0)
        self.assertEqual(WhatsAppMessage.objects.filter(
            appointment=appointment, dedupe_key__contains=':reminder-',
        ).count(), 2)

    def test_stop_revokes_whatsapp_consent_and_cancels_pending_reminders(self):
        PatientConsent.objects.create(
            patient=self.patient, consent_type='whatsapp_notifications', granted=True,
        )
        appointment = Appointment.objects.create(
            patient=self.patient, doctor=self.doctor,
            scheduled_at=timezone.now() + timezone.timedelta(hours=30), token_number=1,
        )
        process_whatsapp_automation()
        self.post_whatsapp('stop-message', 'STOP')
        reminders = WhatsAppMessage.objects.filter(
            appointment=appointment, dedupe_key__contains=':reminder-',
        )
        self.assertEqual(reminders.count(), 2)
        self.assertFalse(reminders.exclude(status='cancelled').exists())
        self.assertFalse(PatientConsent.objects.filter(
            patient=self.patient, consent_type='whatsapp_notifications',
        ).order_by('-created_at', '-pk').first().granted)

    def test_reception_can_save_doctor_hours_and_booking_respects_them(self):
        self.client.login(username='staff', password='StrongPass123!')
        day = timezone.localdate() + timezone.timedelta(days=1)
        while day.weekday() != 0:
            day += timezone.timedelta(days=1)
        response = self.client.post(reverse('doctor_schedules'), {
            'doctor': self.doctor.pk, 'weekday': day.weekday(),
            'starts_at': '09:00', 'ends_at': '11:00', 'slot_minutes': '30',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(DoctorAvailability.objects.count(), 1)
        appointment_time = timezone.make_aware(
            datetime.combine(day, time(9)), timezone.get_current_timezone(),
        )
        response = self.client.post(reverse('appointment_book'), {
            'patient': self.patient.pk, 'doctor': self.doctor.pk,
            'scheduled_at': appointment_time.strftime('%Y-%m-%dT%H:%M'),
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Appointment.objects.count(), 1)
        response = self.client.post(reverse('appointment_book'), {
            'patient': self.patient.pk, 'doctor': self.doctor.pk,
            'scheduled_at': appointment_time.strftime('%Y-%m-%dT%H:%M'),
        })
        self.assertContains(response, 'outside the doctor schedule or is no longer available.')
        self.assertEqual(Appointment.objects.count(), 1)

    def test_consultation_completion_queues_feedback_and_followup(self):
        self.client.login(username='staff', password='StrongPass123!')
        PatientConsent.objects.create(
            patient=self.patient, consent_type='whatsapp_notifications', granted=True,
        )
        appointment = Appointment.objects.create(
            patient=self.patient, doctor=self.doctor,
            scheduled_at=timezone.now(), token_number=1,
        )
        followup_date = timezone.localdate() + timezone.timedelta(days=2)
        response = self.client.post(reverse('consultation', kwargs={'pk': appointment.pk}), {
            'diagnosis': 'Routine check', 'follow_up_date': followup_date.isoformat(), 'completed': 'on',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(WhatsAppMessage.objects.filter(
            appointment=appointment, template_name='appointment_feedback',
        ).count(), 1)
        followup = WhatsAppMessage.objects.get(dedupe_key__startswith='consultation:')
        self.assertEqual(followup.template_name, 'followup_reminder')
        self.assertEqual(followup.scheduled_at.date(), followup_date)

    def test_doctor_schedule_drives_available_slots(self):
        day = timezone.localdate() + timezone.timedelta(days=1)
        while day.weekday() != 0:
            day += timezone.timedelta(days=1)
        DoctorAvailability.objects.create(
            doctor=self.doctor, weekday=day.weekday(),
            starts_at=time(9), ends_at=time(11), slot_minutes=30,
        )
        self.assertEqual(
            [slot.strftime('%H:%M') for slot in available_slots(self.doctor, day)],
            ['09:00', '09:30', '10:00', '10:30'],
        )
        occupied = timezone.make_aware(datetime.combine(day, time(9)), timezone.get_current_timezone())
        Appointment.objects.create(
            patient=self.patient, doctor=self.doctor, scheduled_at=occupied, token_number=1,
        )
        self.assertNotIn(time(9), available_slots(self.doctor, day))

    def test_staff_pages_render(self):
        self.client.login(username='staff', password='StrongPass123!')
        for route in ('ipd', 'insurance', 'laboratory', 'ai_platform', 'operations', 'doctors',
                      'performance', 'security_centre', 'profile', 'revenue', 'payments',
                      'whatsapp_inbox', 'doctor_schedules'):
            response = self.client.get(reverse(route))
            self.assertEqual(response.status_code, 200, route)

    def test_ipd_admission_approval_and_discharge_release_bed(self):
        self.client.login(username='staff', password='StrongPass123!')
        bed = Bed.objects.create(ward='General', bed_number='GEN-01')
        response = self.client.post(reverse('ipd'), {
            'action': 'admit', 'patient': self.patient.pk, 'bed': bed.pk,
            'doctor': self.doctor.pk, 'admission_type': 'PLANNED',
            'approval_required': 'on', 'reason': 'Observation',
        })
        self.assertEqual(response.status_code, 302)
        admission = Admission.objects.get()
        self.assertEqual(admission.status, 'Pending Approval')
        self.assertFalse(bed.occupied)
        self.client.post(reverse('admission_action', kwargs={'pk': admission.pk, 'action': 'approve'}))
        bed.refresh_from_db()
        admission.refresh_from_db()
        self.assertTrue(bed.occupied)
        self.assertEqual(admission.status, 'Admitted')
        self.client.post(reverse('admission_action', kwargs={'pk': admission.pk, 'action': 'discharge'}))
        bed.refresh_from_db()
        self.assertFalse(bed.occupied)

    def test_lab_order_review_and_report_gate(self):
        self.client.login(username='staff', password='StrongPass123!')
        test = LabTest.objects.create(name='CBC', code='CBC-T', price=Decimal('500'))
        self.client.post(reverse('laboratory'), {'action': 'order', 'patient': self.patient.pk, 'test': test.pk})
        order = LabOrder.objects.get()
        self.client.post(reverse('lab_order_action', kwargs={'pk': order.pk, 'action': 'collect'}))
        self.client.post(reverse('lab_order_action', kwargs={'pk': order.pk, 'action': 'result'}), {'result': 'Normal'})
        self.client.post(reverse('lab_order_action', kwargs={'pk': order.pk, 'action': 'review'}))
        order.refresh_from_db()
        self.assertEqual(order.status, 'Reviewed')
        self.assertEqual(self.client.get(reverse('lab_report_pdf', kwargs={'pk': order.pk})).status_code, 200)

    def test_insurance_claim_lifecycle(self):
        self.client.login(username='staff', password='StrongPass123!')
        appointment = Appointment.objects.create(patient=self.patient, doctor=self.doctor,
                                                 scheduled_at=timezone.now(), token_number=1)
        from .models import Bill
        bill = Bill.objects.create(patient=self.patient, appointment=appointment, amount=Decimal('750'))
        provider = InsuranceProvider.objects.create(name='Test Payer')
        policy = InsurancePolicy.objects.create(patient=self.patient, provider=provider,
                                                 policy_number='POL-1', coverage_limit=Decimal('750'))
        self.client.post(reverse('insurance'), {'action': 'claim', 'bill': bill.pk,
                          'policy': policy.pk, 'amount': '500'})
        claim = InsuranceClaim.objects.get()
        self.client.post(reverse('insurance_claim_action', kwargs={'pk': claim.pk, 'action': 'submit'}))
        self.client.post(reverse('insurance_claim_action', kwargs={'pk': claim.pk, 'action': 'approve'}),
                         {'approved_amount': '500'})
        self.client.post(reverse('insurance_claim_action', kwargs={'pk': claim.pk, 'action': 'settle'}))
        claim.refresh_from_db()
        self.assertEqual(claim.status, 'Settled')

    def test_ai_insight_requires_human_review_action(self):
        self.client.login(username='staff', password='StrongPass123!')
        insight = AIInsight.objects.create(title='Test', description='Review me', confidence=Decimal('0.80'))
        response = self.client.post(reverse('review_insight', kwargs={'pk': insight.pk, 'action': 'accept'}))
        insight.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(insight.status, 'Accepted')
        self.assertEqual(insight.reviewed_by, self.user)

    def test_data_export_requires_explicit_consent(self):
        self.client.login(username='staff', password='StrongPass123!')
        response = self.client.post(reverse('export_patient'), {'patient': self.patient.pk, 'purpose': 'care'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('security_centre'))
        PatientConsent.objects.create(patient=self.patient, consent_type='data_export', granted=True, details='care')
        response = self.client.post(reverse('export_patient'), {'patient': self.patient.pk, 'purpose': 'care'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/json')

    def test_performance_button_creates_record(self):
        self.client.login(username='staff', password='StrongPass123!')
        response = self.client.post(reverse('run_performance'), {'requests': '5'})
        self.assertEqual(response.status_code, 302)
        from .models import PerformanceRun
        run = PerformanceRun.objects.get()
        self.assertEqual(run.requests, 5)
        self.assertEqual(run.failures, 0)

    def test_mfa_enrollment_and_login_challenge(self):
        self.client.login(username='staff', password='StrongPass123!')
        self.client.post(reverse('mfa_action', kwargs={'action': 'start'}))
        security = UserSecurity.objects.get(user=self.user)
        key = base64.urlsafe_b64encode(hashlib.sha256(settings.SECRET_KEY.encode()).digest())
        secret = Fernet(key).decrypt(security.encrypted_totp_secret.encode()).decode()
        code = pyotp.TOTP(secret).now()
        self.client.post(reverse('mfa_action', kwargs={'action': 'confirm'}), {'code': code})
        security.refresh_from_db()
        self.assertTrue(security.mfa_enabled)
        self.client.logout()
        response = self.client.post(reverse('login'), {'username': 'staff', 'password': 'StrongPass123!'})
        self.assertContains(response, 'Authenticator code')
        code = pyotp.TOTP(secret).now()
        response = self.client.post(reverse('login'), {
            'username': 'staff', 'password': 'StrongPass123!', 'mfa_code': code,
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('dashboard'))

    def test_surgery_schedule_actions_and_radiology_report(self):
        self.client.login(username='staff', password='StrongPass123!')
        bed = Bed.objects.create(ward='ICU', bed_number='ICU-T')
        admission = Admission.objects.create(patient=self.patient, bed=bed, admission_number='ADM-TEST',
                                             status='Admitted', approval_status='Not Required')
        response = self.client.post(reverse('ipd'), {
            'action': 'surgery', 'admission': admission.pk, 'title': 'Procedure',
            'surgeon': self.doctor.pk, 'scheduled_at': '2026-12-20T09:30',
            'operating_room': 'OT-1',
        })
        self.assertEqual(response.status_code, 302)
        from .models import SurgerySchedule, RadiologyOrder
        surgery = SurgerySchedule.objects.get()
        self.assertTrue(timezone.is_aware(surgery.scheduled_at))
        self.client.post(reverse('surgery_action', kwargs={'pk': surgery.pk, 'action': 'start'}))
        self.client.post(reverse('surgery_action', kwargs={'pk': surgery.pk, 'action': 'complete'}))
        surgery.refresh_from_db()
        self.assertEqual(surgery.status, 'Completed')
        order = RadiologyOrder.objects.create(patient=self.patient, modality='X-Ray', body_site='Chest')
        self.client.post(reverse('radiology_action', kwargs={'pk': order.pk, 'action': 'start'}))
        self.client.post(reverse('radiology_action', kwargs={'pk': order.pk, 'action': 'report'}), {'report': 'No acute findings'})
        self.client.post(reverse('radiology_action', kwargs={'pk': order.pk, 'action': 'review'}))
        order.refresh_from_db()
        self.assertEqual(order.status, 'Reviewed')

    def test_nurse_shift_open_and_close(self):
        self.client.login(username='staff', password='StrongPass123!')
        page = self.client.get(reverse('ipd'), {'tab': 'nursing'})
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Open a nurse shift')
        response = self.client.post(reverse('ipd'), {
            'action': 'nurse_shift', 'nurse': self.user.pk, 'ward': 'ICU',
            'starts_at': '2026-12-20T08:00', 'ends_at': '2026-12-20T20:00',
        })
        self.assertEqual(response.status_code, 302)
        shift = NurseShift.objects.get()
        self.assertTrue(shift.is_open)
        response = self.client.post(reverse('nurse_shift_action', kwargs={'pk': shift.pk, 'action': 'close'}))
        self.assertEqual(response.status_code, 302)
        shift.refresh_from_db()
        self.assertFalse(shift.is_open)


class SeedDemoDepartmentsCommandTests(TestCase):
    def test_seed_is_idempotent_and_preserves_existing_department_details(self):
        existing = Department.objects.create(
            name="Cardiology",
            description="Clinic's existing department description.",
        )
        output = StringIO()

        call_command("seed_demo_departments", stdout=output)
        call_command("seed_demo_departments", stdout=output)

        self.assertEqual(Department.objects.count(), 6)
        existing.refresh_from_db()
        self.assertEqual(
            existing.description,
            "Clinic's existing department description.",
        )
        self.assertIn("Created 0 demo departments; 6 already existed.", output.getvalue())
