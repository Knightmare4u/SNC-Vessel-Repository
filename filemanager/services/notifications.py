from django.conf import settings
from django.urls import reverse

from ..emails import send_email
from ..utils import display_name


def _absolute_url(path):
    # Emails are sent without a request to build the URL from
    return settings.BASE_URL.rstrip('/') + path


def _signing_turn_context(signer):
    signing_request = signer.signing_request
    return {
        'recipient_name': display_name(signer.user),
        'sender_name': display_name(signing_request.created_by),
        'filename': signing_request.filename,
        'signing_order': signer.signing_order,
        'signer_count': signing_request.signers.count(),
        'url': _absolute_url(reverse('signing_sign', args=[signing_request.pk])),
    }


def notify_signing_turn(signer):
    """Tell a signer it is their turn."""
    if not signer.user.email:
        return
    send_email(
        subject=(
            '[SNSeaFiles] A document is waiting for your signature: '
            f'{signer.signing_request.filename}'
        ),
        recipients=[signer.user.email],
        template='filemanager/emails/signing_turn',
        context=_signing_turn_context(signer),
    )


def notify_signer_replaced(signing_request, replaced_signer):
    """Tell the user whose turn it was that they no longer have to sign. Without a
    link, as the request is no longer theirs to open."""
    if not (replaced_signer.is_active and replaced_signer.email):
        return
    send_email(
        subject=f'[SNSeaFiles] You no longer need to sign: {signing_request.filename}',
        recipients=[replaced_signer.email],
        template='filemanager/emails/signing_replaced',
        context={
            'recipient_name': display_name(replaced_signer),
            'filename': signing_request.filename,
        },
    )


def notify_signing_reminder(signer, waiting_days):
    """Remind a signer whose turn has been waiting. Same email as their turn
    notice, saying how long it has waited. Sent right away (scheduled job)."""
    if not signer.user.email:
        return
    send_email(
        subject=(
            '[SNSeaFiles] A document is still waiting for your signature: '
            f'{signer.signing_request.filename}'
        ),
        recipients=[signer.user.email],
        template='filemanager/emails/signing_turn',
        context={**_signing_turn_context(signer), 'waiting_days': waiting_days},
        background=False,
    )


def notify_signing_escalation(signer, recipient, waiting_days):
    """Tell recipient that the signer is late. Sent right away (scheduled job);
    returns whether it was."""
    signing_request = signer.signing_request
    signer_name = display_name(signer.user)
    return send_email(
        subject=(
            f'[SNSeaFiles] Follow-up required: {signer_name} has not signed '
            f'{signing_request.filename}'
        ),
        recipients=[recipient.email],
        template='filemanager/emails/signing_escalation',
        context={
            'recipient_name': display_name(recipient),
            'signer_name': signer_name,
            'signer_active': signer.user.is_active,
            'filename': signing_request.filename,
            'waiting_days': waiting_days,
            'url': _absolute_url(reverse('signing_detail', args=[signing_request.pk])),
        },
        background=False,
    )


def notify_signing_comment(signer):
    """Tell the sender what a signer commented as they signed."""
    signing_request = signer.signing_request
    sender = signing_request.created_by
    # The sender's own comment needs no notice
    if not sender.email or sender == signer.user:
        return
    send_email(
        subject=(
            f'[SNSeaFiles] {display_name(signer.user)} commented while signing: '
            f'{signing_request.filename}'
        ),
        recipients=[sender.email],
        template='filemanager/emails/signing_comment',
        context={
            'recipient_name': display_name(sender),
            'signer_name': display_name(signer.user),
            'filename': signing_request.filename,
            'comment': signer.comment,
            'url': _absolute_url(reverse('signing_detail', args=[signing_request.pk])),
        },
    )


def notify_signing_completed(signing_request, detail, actor):
    """Tell the sender, signers and notify_users that everyone has signed, with
    each signer's comment. The sender always gets it, to keep as a record; anyone
    else who signed last (actor) completed it and has just seen the result."""
    signers = list(signing_request.signers.select_related('user'))
    others = [*(signer.user for signer in signers), *signing_request.notify_users.all()]
    users = [signing_request.created_by, *(u for u in others if u != actor)]
    recipients = list(dict.fromkeys(u.email for u in users if u.email))
    if not recipients:
        return

    send_email(
        subject=(
            '[SNSeaFiles] A document has been fully signed: '
            f'{signing_request.filename}'
        ),
        recipients=recipients,
        template='filemanager/emails/signing_completed',
        context={
            'filename': signing_request.filename,
            'written_back': detail['written_back'],
            'signers': [
                {
                    'order': signer.signing_order,
                    'name': display_name(signer.user),
                    'signed_at': signer.signed_at,
                    'comment': signer.comment,
                }
                for signer in signers
            ],
            'url': _absolute_url(reverse('signing_detail', args=[signing_request.pk])),
        },
    )
