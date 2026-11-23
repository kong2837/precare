from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('fitbit', '0005_fitbitaccount_participant_ended_at_and_more'),
    ]

    operations = [
        migrations.AlterField(
            model_name='fitbitminutemetric',
            name='sleep_stage',
            field=models.CharField(
                choices=[('wake', '깸'), ('light', '얕은잠'), ('deep', '깊은잠'),
                         ('rem', 'REM'), ('asleep', '수면(상세 단계 미분류)')],
                help_text='수면 단계(wake/light/deep/rem/asleep)',
                max_length=6,
                null=True,
            ),
        ),
    ]
