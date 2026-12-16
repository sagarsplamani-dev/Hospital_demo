import uuid
from datetime import datetime

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .models import (
    Appointment, Bill, Department, Doctor, Patient, PatientConsent, QueueEntry, WhatsAppConversation,
    WhatsAppMessage,
)
from .whatsapp import (
    normalize_phone, patient_has_whatsapp_consent, queue_appointment_confirmation,
    queue_appointment_reminders, queue_whatsapp_text,
)
from .scheduling import available_slots, is_available_slot


def _reply(conversation, body):
    conversation.save()
    return queue_whatsapp_text(conversation.phone, body, conversation=conversation)


def _department_menu():
    return list(Department.objects.filter(
        doctor__is_active=True,
    ).distinct().order_by('name'))


def _doctor_menu(department):
    return list(Doctor.objects.filter(
        department=department, is_active=True,
    ).select_related('user').order_by('user__first_name', 'user__last_name', 'user__username'))


def _menu(items, label):
    return f"Please choose a {label} by number:\n" + '\n'.join(
        f'{index}. {item}' for index, item in enumerate(items, start=1)
    )


def _select(items, text):
    choice = text.strip()
    if choice.isdigit() and 1 <= int(choice) <= len(items):
        return items[int(choice) - 1]
    return next((item for item in items if str(item).casefold() == choice.casefold()), None)


def _patient_for_phone(phone):
    digits = normalize_phone(phone)
    exact = list(Patient.objects.filter(phone=digits)[:2])
    if len(exact) == 1:
        return exact[0], False
    if len(exact) > 1:
        return None, True
    if len(digits) < 10:
        return None, False
    tail = digits[-10:]
    candidates = Patient.objects.filter(phone__endswith=digits[-4:]).only('id', 'phone')
    matches = [
        patient for patient in candidates
        if normalize_phone(patient.phone) == digits or normalize_phone(patient.phone).endswith(tail)
    ]
    if len(matches) == 1:
        return matches[0], False
    return None, len(matches) > 1


def _book_appointment(conversation, patient):
    data = conversation.data
    doctor = Doctor.objects.filter(
        pk=data.get('doctor_id'), is_active=True,
    ).select_related('department', 'user').first()
    if not doctor:
        conversation.state = 'department'
        conversation.data = {}
        return _reply(conversation, 'That doctor is no longer available. ' + _menu(_department_menu(), 'department'))

    scheduled_at = timezone.make_aware(
        datetime.combine(
            datetime.strptime(data['date'], '%Y-%m-%d').date(),
            datetime.strptime(data['time'], '%H:%M').time(),
        ),
        timezone.get_current_timezone(),
    )
    if scheduled_at <= timezone.now():
        conversation.state = 'date'
        conversation.data.pop('time', None)
        return _reply(conversation, 'That time has passed. Please send a future date in YYYY-MM-DD format.')

    exists = Appointment.objects.filter(
        doctor=doctor,
        scheduled_at=scheduled_at,
        status__in=('Booked', 'Checked-In', 'In Consultation'),
    ).exists()
    if exists:
        conversation.state = 'time'
        return _reply(conversation, 'That slot is already booked. Please send another time in HH:MM format.')
    if not is_available_slot(doctor, scheduled_at):
        slots = available_slots(doctor, scheduled_at.date())
        conversation.state = 'time'
        if slots:
            return _reply(conversation, 'That time is outside the doctor schedule. Available times:\n' + _menu(
                [slot.strftime('%H:%M') for slot in slots], 'time',
            ))
        conversation.state = 'date'
        return _reply(conversation, 'There are no available times on that date. Please choose another date (YYYY-MM-DD).')

    try:
        with transaction.atomic():
            token = Appointment.objects.filter(
                scheduled_at__date=scheduled_at.date(), doctor=doctor,
            ).count() + 1
            appointment = Appointment.objects.create(
                patient=patient, doctor=doctor, scheduled_at=scheduled_at,
                token_number=token, reason='Booked via WhatsApp',
            )
            QueueEntry.objects.create(appointment=appointment)
            Bill.objects.create(patient=patient, appointment=appointment, amount=doctor.consultation_fee)
            queue_appointment_confirmation(appointment, conversation=conversation, use_text=True)
    except IntegrityError:
        conversation.state = 'time'
        return _reply(conversation, 'That slot was just taken. Please send another time in HH:MM format.')

    conversation.patient = patient
    conversation.data['appointment_id'] = appointment.pk
    if patient_has_whatsapp_consent(patient):
        queue_appointment_reminders(appointment)
        conversation.state = 'done'
        conversation.status = 'resolved'
    else:
        conversation.state = 'notification_consent'
    conversation.save()
    if conversation.state == 'notification_consent':
        _reply(conversation, 'Reply YES if you agree to receive appointment reminders on WhatsApp, or NO to skip them.')
    else:
        _reply(conversation, 'Your appointment is confirmed. Reply BOOK any time to make another appointment.')
    return appointment


def _create_patient(conversation, text):
    fields = [part.strip() for part in text.split('|')]
    if len(fields) != 3 or not all(fields):
        return _reply(
            conversation,
            'Please send the details in this format: Full name | date of birth (YYYY-MM-DD) | gender.',
        )
    if len(fields[0]) > 150 or len(fields[2]) > 20:
        return _reply(conversation, 'Please keep the full name to 150 characters and gender to 20 characters or fewer.')
    try:
        date_of_birth = datetime.strptime(fields[1], '%Y-%m-%d').date()
    except ValueError:
        return _reply(conversation, 'Please enter the date of birth as YYYY-MM-DD.')
    if date_of_birth >= timezone.localdate():
        return _reply(conversation, 'Please enter a valid date of birth in the past.')
    patient = Patient.objects.create(
        patient_code=f"WA-{uuid.uuid4().hex[:10].upper()}",
        full_name=fields[0],
        date_of_birth=date_of_birth,
        gender=fields[2],
        phone=normalize_phone(conversation.phone),
    )
    conversation.patient = patient
    return _book_appointment(conversation, patient)


def process_whatsapp_inbound(conversation: WhatsAppConversation, body: str):
    text = body.strip()
    lowered = text.casefold()
    if lowered in ('stop', 'unsubscribe', 'opt out'):
        patient = conversation.patient or _patient_for_phone(conversation.phone)[0]
        if patient:
            PatientConsent.objects.create(
                patient=patient, consent_type='whatsapp_notifications', granted=False,
                details='Patient replied STOP on WhatsApp.',
            )
            WhatsAppMessage.objects.filter(
                appointment__patient=patient, status='pending',
            ).filter(
                Q(dedupe_key__contains=':reminder-')
                | Q(dedupe_key__contains=':followup:')
                | Q(dedupe_key__endswith=':feedback'),
            ).update(status='cancelled')
        conversation.state = 'done'
        conversation.status = 'resolved'
        conversation.data = {}
        return _reply(conversation, 'You will not receive further WhatsApp reminders. Message BOOK to restart.')

    if conversation.state in ('done', 'closed') or lowered in ('hi', 'hello', 'start', 'book', 'appointment'):
        conversation.state = 'department'
        conversation.status = 'open'
        conversation.data = {}
        departments = _department_menu()
        if not departments:
            conversation.state = 'needs_staff'
            return _reply(conversation, 'No doctors are available for online booking right now. Reception will assist you.')
        return _reply(
            conversation,
            f"Welcome to {settings.HOSPITAL_NAME}. "
            + _menu(departments, 'department'),
        )

    if conversation.state == 'department':
        departments = _department_menu()
        department = _select(departments, text)
        if not department:
            return _reply(conversation, _menu(departments, 'department'))
        doctors = _doctor_menu(department)
        conversation.state = 'doctor'
        conversation.data = {'department_id': department.pk}
        return _reply(conversation, _menu(doctors, 'doctor'))

    if conversation.state == 'doctor':
        department = Department.objects.filter(pk=conversation.data.get('department_id')).first()
        doctors = _doctor_menu(department) if department else []
        doctor = _select(doctors, text)
        if not doctor:
            return _reply(conversation, _menu(doctors, 'doctor') if doctors else 'Please restart by sending BOOK.')
        conversation.state = 'date'
        conversation.data['doctor_id'] = doctor.pk
        return _reply(conversation, 'What date would you prefer? Please use YYYY-MM-DD.')

    if conversation.state == 'date':
        try:
            selected_date = datetime.strptime(text, '%Y-%m-%d').date()
        except ValueError:
            return _reply(conversation, 'Please send the date as YYYY-MM-DD.')
        if selected_date < timezone.localdate():
            return _reply(conversation, 'Please choose today or a future date, using YYYY-MM-DD.')
        doctor = Doctor.objects.filter(pk=conversation.data.get('doctor_id'), is_active=True).first()
        if not doctor:
            conversation.state = 'department'
            conversation.data = {}
            return _reply(conversation, 'That doctor is no longer available. Please send BOOK to start again.')
        slots = available_slots(doctor, selected_date)
        conversation.data['date'] = selected_date.isoformat()
        conversation.state = 'time'
        if slots is not None:
            if not slots:
                conversation.state = 'date'
                return _reply(conversation, 'That doctor has no available times on this date. Please choose another date (YYYY-MM-DD).')
            return _reply(conversation, 'Available times:\n' + _menu(
                [slot.strftime('%H:%M') for slot in slots], 'time',
            ))
        return _reply(conversation, 'What time would you prefer? Please use 24-hour HH:MM, for example 14:30.')

    if conversation.state == 'time':
        doctor = Doctor.objects.filter(pk=conversation.data.get('doctor_id'), is_active=True).first()
        selected_date = datetime.strptime(conversation.data['date'], '%Y-%m-%d').date()
        slots = available_slots(doctor, selected_date) if doctor else []
        if slots is not None:
            selected_time = _select(
                [slot.strftime('%H:%M') for slot in slots], text,
            )
            if selected_time is None:
                if slots:
                    return _reply(conversation, 'Please choose an available time:\n' + _menu(
                        [slot.strftime('%H:%M') for slot in slots], 'time',
                    ))
                conversation.state = 'date'
                return _reply(conversation, 'Those times are no longer available. Please choose another date (YYYY-MM-DD).')
            selected_time = datetime.strptime(selected_time, '%H:%M').time()
        else:
            try:
                selected_time = datetime.strptime(text, '%H:%M').time()
            except ValueError:
                return _reply(conversation, 'Please send the time in 24-hour HH:MM format, for example 14:30.')
        conversation.data['time'] = selected_time.isoformat(timespec='minutes')
        patient, ambiguous = _patient_for_phone(conversation.phone)
        if ambiguous:
            conversation.state = 'needs_staff'
            return _reply(conversation, 'We need reception to verify your patient record. Please contact the clinic.')
        if patient:
            return _book_appointment(conversation, patient)
        conversation.state = 'patient_details'
        return _reply(
            conversation,
            'To create your patient record, send: Full name | date of birth (YYYY-MM-DD) | gender.',
        )

    if conversation.state == 'patient_details':
        return _create_patient(conversation, text)

    if conversation.state == 'notification_consent':
        if lowered not in ('yes', 'y', 'no', 'n'):
            return _reply(conversation, 'Please reply YES to receive reminders or NO to skip WhatsApp reminders.')
        patient = conversation.patient
        granted = lowered in ('yes', 'y')
        if patient:
            PatientConsent.objects.create(
                patient=patient, consent_type='whatsapp_notifications', granted=granted,
                details='Patient confirmed WhatsApp appointment reminder preference.',
            )
        if granted:
            appointment = Appointment.objects.filter(pk=conversation.data.get('appointment_id')).select_related(
                'patient', 'doctor__user', 'doctor__department',
            ).first()
            if appointment:
                queue_appointment_reminders(appointment)
        conversation.state = 'done'
        conversation.status = 'resolved'
        return _reply(conversation, 'Thanks. Your preference has been saved. Message BOOK to make another appointment.')

    conversation.state = 'department'
    conversation.data = {}
    departments = _department_menu()
    if not departments:
        conversation.state = 'needs_staff'
        return _reply(conversation, 'Reception will assist you. You can message BOOK later to try again.')
    return _reply(conversation, 'To start a booking, choose a department:\n' + _menu(departments, 'department'))
