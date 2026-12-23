from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("filemanager", "0011_signer_activated_at"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="signingfield",
            name="unique_signer_field_type_except_signature",
        ),
        migrations.AddConstraint(
            model_name="signingfield",
            constraint=models.UniqueConstraint(
                condition=models.Q(("field_type", "comment")),
                fields=("signer", "field_type"),
                name="unique_signer_comment_box",
            ),
        ),
    ]
