import time

from django.core.management.base import BaseCommand, CommandError

from core.automation import process_whatsapp_automation


class Command(BaseCommand):
    help = 'Queue appointment reminders and dispatch due WhatsApp messages'

    def add_arguments(self, parser):
        parser.add_argument('--loop', action='store_true', help='Repeat until stopped')
        parser.add_argument('--interval', type=int, default=10, help='Seconds between runs when looping')

    def handle(self, *args, **options):
        interval = options['interval']
        if interval < 1:
            raise CommandError('--interval must be at least one second')
        while True:
            result = process_whatsapp_automation()
            self.stdout.write(
                f"Queued {result['queued']}; sent {result['sent']}; failures/retries {result['failed']}"
            )
            if not options['loop']:
                break
            time.sleep(interval)
