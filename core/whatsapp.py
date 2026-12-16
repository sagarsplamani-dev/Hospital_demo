import os
from datetime import datetime, time, timedelta

import requests
from django.utils import timezone

from .models import Appointment, PatientConsent, WhatsAppMessage


def normalize_phone(phone):
    return ''.join(character for character in phone if character.isdigit())


def queue_whatsapp_text(phone, body, *, conversation=None, appointment=None, dedupe_key=None):
    defaults = {
        'recipient': normalize_phone(phone),
        'template_name': '',
        'body': body,
        'conversation': conversation,
        'appointment': appointment,
        'scheduled_at': timezone.now(),
    }
    if dedupe_key:
        message, _ = WhatsAppMessage.objects.get_or_create(dedupe_key=dedupe_key, defaults=defaults)
        return message
    return WhatsAppMessage.objects.create(**defaults)


def queue_whatsapp_template(
    phone, template_name, parameters, *, scheduled_at=None, dedupe_key=None, appointment=None,
    return_created=False,
):
    defaults = {
        'recipient': normalize_phone(phone),
        'template_name': template_name,
        'payload': {'parameters': [str(value) for value in parameters]},
        'scheduled_at': scheduled_at or timezone.now(),
        'appointment': appointment,
    }
    if dedupe_key:
        message, created = WhatsAppMessage.objects.get_or_create(dedupe_key=dedupe_key, defaults=defaults)
        return (message, created) if return_created else message
    return WhatsAppMessage.objects.create(**defaults)


def queue_appointment_confirmation(appointment, *, conversation=None, use_text=False):
    patient = appointment.patient
    scheduled = timezone.localtime(appointment.scheduled_at)
    if use_text:
        body = (
            f"Appointment confirmed for {patient.full_name} with {appointment.doctor} "
            f"({appointment.doctor.department.name}) on {scheduled:%d %b %Y at %H:%M}. "
            f"Token: {appointment.token_number}."
        )
        return queue_whatsapp_text(
            patient.phone, body, conversation=conversation, appointment=appointment,
            dedupe_key=f'appointment:{appointment.pk}:confirmation',
        )
    template = os.getenv('WHATSAPP_TEMPLATE_APPOINTMENT_CONFIRMATION', 'appointment_confirmation')
    return queue_whatsapp_template(
        patient.phone, template,
        [patient.full_name, str(appointment.doctor), appointment.doctor.department.name,
         scheduled.strftime('%d %b %Y'), scheduled.strftime('%H:%M'), appointment.token_number],
        appointment=appointment,
        dedupe_key=f'appointment:{appointment.pk}:confirmation',
    )


def patient_has_whatsapp_consent(patient):
    consent = PatientConsent.objects.filter(
        patient=patient, consent_type='whatsapp_notifications',
    ).order_by('-created_at', '-pk').first()
    return bool(consent and consent.granted)


def _appointment_template(appointment, env_key, default_name, suffix, scheduled_at):
    if not appointment.patient.phone:
        return None
    local_time = timezone.localtime(appointment.scheduled_at)
    return queue_whatsapp_template(
        appointment.patient.phone,
        os.getenv(env_key, default_name),
        [appointment.patient.full_name, str(appointment.doctor),
         local_time.strftime('%d %b %Y'), local_time.strftime('%H:%M')],
        scheduled_at=scheduled_at,
        appointment=appointment,
        dedupe_key=f'appointment:{appointment.pk}:{suffix}',
        return_created=True,
    )


def queue_appointment_reminders(appointment, now=None):
    now = now or timezone.now()
    if (appointment.status not in ('Booked', 'Checked-In')
            or not appointment.patient.phone
            or not patient_has_whatsapp_consent(appointment.patient)):
        return 0
    queued = 0
    for hours, env_key, template, suffix in (
        (24, 'WHATSAPP_TEMPLATE_REMINDER_24H', 'appointment_reminder_24h', 'reminder-24h'),
        (3, 'WHATSAPP_TEMPLATE_REMINDER_3H', 'appointment_reminder_3h', 'reminder-3h'),
    ):
        send_at = appointment.scheduled_at - timedelta(hours=hours)
        if send_at > now:
            _, created = _appointment_template(appointment, env_key, template, suffix, send_at)
            queued += created
    return queued


def queue_followup_reminder(consultation, now=None):
    appointment = consultation.appointment
    patient = appointment.patient
    if (not consultation.completed or not consultation.follow_up_date or not patient.phone
            or not patient_has_whatsapp_consent(patient)):
        return None
    local_now = timezone.localtime(now or timezone.now())
    followup_time = timezone.make_aware(
        datetime.combine(consultation.follow_up_date, time(hour=9)),
        timezone.get_current_timezone(),
    )
    if followup_time <= local_now:
        return None
    return queue_whatsapp_template(
        patient.phone,
        os.getenv('WHATSAPP_TEMPLATE_FOLLOWUP', 'followup_reminder'),
        [patient.full_name, consultation.follow_up_date.strftime('%d %b %Y'), str(appointment.doctor)],
        appointment=appointment,
        scheduled_at=followup_time,
        dedupe_key=f'consultation:{consultation.pk}:followup:{consultation.follow_up_date.isoformat()}',
        return_created=True,
    )


def queue_feedback_request(appointment, scheduled_at):
    if not appointment.patient.phone or not patient_has_whatsapp_consent(appointment.patient):
        return None
    return queue_whatsapp_template(
        appointment.patient.phone,
        os.getenv('WHATSAPP_TEMPLATE_FEEDBACK', 'appointment_feedback'),
        [appointment.patient.full_name, str(appointment.doctor)],
        appointment=appointment,
        scheduled_at=scheduled_at,
        dedupe_key=f'appointment:{appointment.pk}:feedback',
    )


def send_whatsapp_message(message):
    if message.direction != 'outbound':
        raise ValueError('Only outbound WhatsApp messages can be sent.')
    access_token = os.getenv('WHATSAPP_ACCESS_TOKEN', '')
    phone_number_id = os.getenv('WHATSAPP_PHONE_NUMBER_ID', '')
    graph_version = os.getenv('WHATSAPP_GRAPH_VERSION', 'v21.0')
    if not access_token or not phone_number_id:
        raise RuntimeError('WhatsApp credentials are not configured')
    url = f"https://graph.facebook.com/{graph_version}/{phone_number_id}/messages"
    if message.body:
        payload = {
            'messaging_product': 'whatsapp',
            'to': normalize_phone(message.recipient),
            'type': 'text',
            'text': {'body': message.body},
        }
    else:
        stored_payload = message.payload or {}
        parameters = stored_payload.get('parameters')
        if parameters is None and message.template_name == 'appointment_confirmation':
            appointment = message.appointment
            if not appointment and stored_payload.get('appointment_id'):
                appointment = Appointment.objects.select_related(
                    'patient', 'doctor__user', 'doctor__department',
                ).filter(pk=stored_payload['appointment_id']).first()
            if appointment:
                scheduled = timezone.localtime(appointment.scheduled_at)
                parameters = [
                    appointment.patient.full_name, str(appointment.doctor),
                    appointment.doctor.department.name, scheduled.strftime('%d %b %Y'),
                    scheduled.strftime('%H:%M'), appointment.token_number,
                ]
        if parameters is None:
            parameters = [str(value) for value in stored_payload.values()]
        components = []
        if parameters:
            components.append({
                'type': 'body',
                'parameters': [{'type': 'text', 'text': str(value)} for value in parameters],
            })
        template = {
            'name': message.template_name,
            'language': {'code': os.getenv('WHATSAPP_TEMPLATE_LANGUAGE', 'en')},
        }
        if components:
            template['components'] = components
        payload = {
            'messaging_product': 'whatsapp',
            'to': normalize_phone(message.recipient),
            'type': 'template',
            'template': template,
        }
    response = requests.post(url, headers={
        'Authorization': f'Bearer {access_token}',
        'Content-Type': 'application/json',
    }, json=payload, timeout=15)
    response.raise_for_status()
    result = response.json()
    message.status = 'sent'
    message.sent_at = timezone.now()
    message.last_error = ''
    sent_messages = result.get('messages', [])
    if sent_messages:
        message.message_id = sent_messages[0].get('id')
    message.save(update_fields=['status', 'sent_at', 'last_error', 'message_id'])
    return result
