import django.db.models.fields.json
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    # AddIndexConcurrently can't run in a transaction. It builds the index without blocking writes on the
    # extraction table, which is large and written to all the time
    atomic = False

    dependencies = [
        ("etl", "0010_alter_extractiondata_hazard_type"),
    ]

    operations = [
        # An interrupted concurrent build leaves an invalid index, and creating it again fails
        migrations.RunSQL(
            "DROP INDEX CONCURRENTLY IF EXISTS etl_pdc_list_hazard_uuid_idx",
            reverse_sql=migrations.RunSQL.noop,
        ),
        AddIndexConcurrently(
            model_name="extractiondata",
            index=models.Index(
                django.db.models.fields.json.KT("metadata__exposure_list__hazard_uuid"),
                condition=models.Q(("source", 2)),
                name="etl_pdc_list_hazard_uuid_idx",
            ),
        ),
    ]
