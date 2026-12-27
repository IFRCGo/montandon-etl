from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("etl", "0011_extractiondata_etl_pdc_list_hazard_uuid_idx"),
    ]

    operations = [
        # db_default keeps the DB default, so pods still on the old code can insert rows during the deploy
        migrations.AddField(
            model_name="pystacloaddata",
            name="is_historical",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
