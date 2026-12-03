from django.db import migrations, models

from ._sqlite_helper import dbawaremigrations


class Migration(migrations.Migration):
    dependencies = [
        ('main', '0203_remove_team_of_teams'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                dbawaremigrations.RunSQL(
                    sql="CREATE INDEX IF NOT EXISTS main_jobhostsumm_host_id_desc ON main_jobhostsummary (host_id, id DESC)",
                    reverse_sql="DROP INDEX IF EXISTS main_jobhostsumm_host_id_desc",
                    sqlite_sql="CREATE INDEX IF NOT EXISTS main_jobhostsumm_host_id_desc ON main_jobhostsummary (host_id, id DESC)",
                    sqlite_reverse_sql="DROP INDEX IF EXISTS main_jobhostsumm_host_id_desc",
                    mssql_sql="CREATE INDEX main_jobhostsumm_host_id_desc ON main_jobhostsummary (host_id, id DESC)",
                    mssql_reverse_sql="DROP INDEX main_jobhostsumm_host_id_desc ON main_jobhostsummary",
                ),
            ],
            state_operations=[
                migrations.AddIndex(
                    model_name='jobhostsummary',
                    index=models.Index(
                        fields=['host', '-id'],
                        name='main_jobhostsumm_host_id_desc',
                    ),
                ),
            ],
        ),
    ]
