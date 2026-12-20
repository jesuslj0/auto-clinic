import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('appointments', '0023_appointment_source_booking_legacy_label'),
        ('core', '0015_alter_clinic_hold_ttl_minutes'),
    ]

    operations = [
        migrations.CreateModel(
            name='ClinicClosure',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('starts_at', models.DateTimeField()),
                ('ends_at', models.DateTimeField()),
                ('reason', models.CharField(choices=[('holiday', 'Festivo'), ('vacation', 'Vacaciones'), ('team_meeting', 'Reunión de equipo'), ('works', 'Obras o reformas'), ('other', 'Otro')], default='other', max_length=20)),
                ('note', models.CharField(blank=True, max_length=200)),
                ('clinic', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='closures', to='core.clinic')),
            ],
            options={
                'verbose_name': 'cierre de la clínica',
                'verbose_name_plural': 'cierres de la clínica',
                'db_table': 'clinic_closures',
                'ordering': ['starts_at'],
                'indexes': [models.Index(fields=['clinic', 'starts_at', 'ends_at'], name='clinic_closure_span_idx')],
            },
        ),
    ]
