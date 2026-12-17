from django.core.management.base import BaseCommand

from core.models import Department


DEMO_DEPARTMENTS = (
    ("General Medicine", "Primary care and general medical consultations."),
    ("Cardiology", "Heart and cardiovascular care."),
    ("Pediatrics", "Medical care for infants, children, and adolescents."),
    ("Orthopedics", "Bone, joint, and musculoskeletal care."),
    ("Dermatology", "Skin, hair, and nail care."),
    ("Obstetrics and Gynecology", "Women's reproductive and maternity care."),
)


class Command(BaseCommand):
    help = "Create sample clinic departments that are missing from the database"

    def handle(self, *args, **options):
        created = 0
        existing = 0
        for name, description in DEMO_DEPARTMENTS:
            _, was_created = Department.objects.get_or_create(
                name=name,
                defaults={"description": description},
            )
            if was_created:
                created += 1
            else:
                existing += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Created {created} demo departments; {existing} already existed."
            )
        )
