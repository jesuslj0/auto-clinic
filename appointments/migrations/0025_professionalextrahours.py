import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('appointments', '0024_clinicclosure'),
    ]

    operations = [
        migrations.CreateModel(
            name='ProfessionalExtraHours',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('date', models.DateField()),
                ('start_time', models.TimeField()),
                ('end_time', models.TimeField()),
                ('note', models.CharField(blank=True, max_length=200)),
                ('professional', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='extra_hours', to='appointments.professional')),
            ],
            options={
                'verbose_name': 'ampliación de horario',
                'verbose_name_plural': 'ampliaciones de horario',
                'db_table': 'professional_extra_hours',
                'ordering': ['date', 'start_time'],
                'constraints': [
                    models.UniqueConstraint(fields=('professional', 'date', 'start_time'), name='uniq_prof_extra_date_start'),
                ],
            },
        ),
    ]
