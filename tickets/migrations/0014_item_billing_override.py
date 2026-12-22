from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("tickets", "0013_approval_scope_and_schedule"),
    ]

    operations = [
        migrations.AddField(
            model_name="item",
            name="billing_override",
            field=models.CharField(
                blank=True,
                choices=[("", "Auto (rules)"), ("billable", "Billable"),
                         ("non_billable", "Non-billable")],
                default="",
                help_text="Operator override: force this ticket's time billable or non-billable. "
                          "Blank = let billing_rules classify each note.",
                max_length=16,
            ),
        ),
    ]
