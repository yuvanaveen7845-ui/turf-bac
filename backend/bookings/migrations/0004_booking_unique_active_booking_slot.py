from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("bookings", "0003_alter_booking_turf"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="booking",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status__in", ["CANCELLED", "REFUNDED", "NO_SHOW"]), _negated=True),
                fields=("turf", "date", "start_time"),
                name="unique_active_booking_slot",
            ),
        ),
    ]
