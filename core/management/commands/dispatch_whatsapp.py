from django.core.management.base import BaseCommand
import requests
from django.utils import timezone
from core.models import WhatsAppMessage
from core.whatsapp import send_whatsapp_message


class Command(BaseCommand):
    help = 'Dispatch pending WhatsApp messages'

    def handle(self, *args, **options):
        sent = 0
        failed = 0
        for message in WhatsAppMessage.objects.filter(
            direction='outbound', status='pending', scheduled_at__lte=timezone.now(), attempts__lt=5,
        ).order_by('scheduled_at', 'created_at'):
            message.attempts += 1
            message.save(update_fields=['attempts'])
            try:
                send_whatsapp_message(message)
                sent += 1
            except (requests.RequestException, RuntimeError) as exc:
                if message.attempts >= 5:
                    message.status = 'failed'
                message.last_error = str(exc)
                message.save(update_fields=['status', 'last_error'])
                failed += 1
        self.stdout.write(self.style.SUCCESS(f'Dispatched {sent}; failures/retries {failed}'))
