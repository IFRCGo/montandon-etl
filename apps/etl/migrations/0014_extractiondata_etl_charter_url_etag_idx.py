import django.db.models.fields.json
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    # AddIndexConcurrently can't run in a transaction. It builds the index without blocking writes on the
    # extraction table, which is large and written to all the time
    atomic = False

    dependencies = [
        ("etl", "0013_pystacloaddata_loaddata_pi_pending_live"),
    ]

    operations = [
        # An interrupted concurrent build leaves an invalid index, and creating it again fails
        migrations.RunSQL(
            "DROP INDEX CONCURRENTLY IF EXISTS etl_charter_url_etag_idx",
            reverse_sql=migrations.RunSQL.noop,
        ),
        AddIndexConcurrently(
            model_name="extractiondata",
            index=models.Index(
                django.db.models.fields.json.KeyTransform("url", "metadata"),
                django.db.models.fields.json.KeyTransform("s3_etag", "metadata"),
                condition=models.Q(("source", 15)),
                name="etl_charter_url_etag_idx",
            ),
        ),
    ]
