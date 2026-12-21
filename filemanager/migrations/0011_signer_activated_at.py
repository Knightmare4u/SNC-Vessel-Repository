from django.db import migrations


def set_activated_at(apps, schema_editor):
    """For signers already waiting: when the person before them signed, or for the
    first signer, when the request was sent."""
    Signer = apps.get_model("filemanager", "Signer")
    for signer in Signer.objects.filter(status="pending").select_related(
        "signing_request"
    ):
        previous = (
            Signer.objects.filter(
                signing_request=signer.signing_request,
                signing_order__lt=signer.signing_order,
            )
            .order_by("-signing_order")
            .first()
        )
        signer.activated_at = (
            previous.signed_at if previous else signer.signing_request.sent_at
        )
        signer.save(update_fields=["activated_at"])


class Migration(migrations.Migration):

    dependencies = [
        ("filemanager", "0010_signing_escalation"),
    ]

    operations = [
        migrations.RunPython(set_activated_at, migrations.RunPython.noop),
    ]
