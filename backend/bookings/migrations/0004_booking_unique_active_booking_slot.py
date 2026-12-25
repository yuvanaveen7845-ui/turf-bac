import datetime
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("bookings", "0003_alter_booking_turf"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="booking",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("date__gte", datetime.date(2026, 12, 25)),
                    ("status__in", ["UPCOMING", "CONFIRMED", "CHECKED_IN", "IN_PROGRESS", "COMPLETED"]),
                ),
                fields=("turf", "date", "start_time"),
                name="unique_active_booking_slot",
            ),
        ),
    ]
