from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    # AddIndexConcurrently can't run in a transaction. It builds the index without blocking writes on the
    # load table, which is large and written to all the time
    atomic = False

    dependencies = [
        ("etl", "0012_pystacloaddata_is_historical"),
    ]

    operations = [
        # An interrupted concurrent build leaves an invalid index, and creating it again fails
        migrations.RunSQL(
            "DROP INDEX CONCURRENTLY IF EXISTS loaddata_pi_pending_live",
            reverse_sql=migrations.RunSQL.noop,
        ),
        AddIndexConcurrently(
            model_name="pystacloaddata",
            index=models.Index(
                condition=models.Q(("is_historical", False), ("status", 1)),
                fields=["id"],
                name="loaddata_pi_pending_live",
            ),
        ),
    ]
