import base64
import io
import json
import os
from datetime import datetime, timedelta, timezone
from unittest import mock

from django.contrib.auth.models import Permission, User
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.mail import EmailMultiAlternatives
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils.timezone import localtime
from PIL import Image, ImageDraw
from pypdf import PdfReader, PdfWriter

from .. import emails
from ..models import (
    FileActivity,
    Signer,
    SigningEscalation,
    SigningRequest,
    UserProfile,
    UserSignature,
)
from ..services import filesystem, notifications
from ..services import signing as signing_service
from ..utils import display_name
from .base import StorageTestCase, no_static_manifest


def make_pdf(pages=1, password=None):
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    if password:
        writer.encrypt(password)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def make_signature(blank=False):
    img = Image.new('RGBA', (300, 100), (0, 0, 0, 0))
    if not blank:
        ImageDraw.Draw(img).line((20, 50, 280, 60), fill='black', width=3)
    output = io.BytesIO()
    img.save(output, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(output.getvalue()).decode()


@no_static_manifest
class SigningTests(StorageTestCase):
    @classmethod
    def setUpTestData(cls):
        # Starting a request needs the permission and write access to the folder
        cls.sender = cls.make_user('sender', [('/A', 'write')])
        cls.sender.user_permissions.add(
            Permission.objects.get(codename='request_signatures')
        )
        cls.signer1 = cls.make_user('signer1')
        cls.signer2 = cls.make_user('signer2')
        cls.watcher = cls.make_user('watcher')
        cls.outsider = cls.make_user('outsider')
        for user in (cls.sender, cls.signer1, cls.signer2, cls.watcher, cls.outsider):
            user.email = f'{user.username}@x.com'
            user.save()

    def setUp(self):
        super().setUp()
        override = override_settings(MEDIA_ROOT=os.path.join(self.tmp, 'media'))
        override.enable()
        self.addCleanup(override.disable)
        # Send in the test's thread so mail.outbox is filled before asserting
        patcher = mock.patch.object(emails, '_deliver_in_background', emails._deliver)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.original = make_pdf()
        self.make_file('A/doc.pdf', self.original)

    def overwrite(self, rel, content):
        """Change a file on disk outside the site, e.g. on the shared folder."""
        with open(filesystem.resolve_file(rel).file.path, 'wb') as f:
            f.write(content)

    def create_request(
        self,
        signers=None,
        notify=(),
        placement_mode='auto',
        source_path='A/doc.pdf',
        actor=None,
    ):
        """None in signers leaves that row blank."""
        signers = signers or [self.signer1, self.signer2]
        data = {
            'source_path': source_path,
            'placement_mode': placement_mode,
            'notify_users': [u.pk for u in notify],
            'signers-TOTAL_FORMS': len(signers),
            'signers-INITIAL_FORMS': 0,
            'signers-MIN_NUM_FORMS': 1,
            'signers-MAX_NUM_FORMS': 20,
        }
        for i, user in enumerate(signers):
            data[f'signers-{i}-user'] = user.pk if user else ''
        self.login(actor or self.sender)
        # Emails are sent on commit, which TestCase never reaches by itself
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse('signing_create'), data)

    def post_signature(self, user, signing_request, data):
        self.login(user)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse('signing_sign', args=[signing_request.pk]), data
            )

    def sign_as(self, user, signing_request):
        return self.post_signature(
            user, signing_request, {'source': 'drawn', 'signature': make_signature()}
        )

    def signer_status(self, signing_request, user):
        return signing_request.signers.get(user=user).status

    # ---- Starting a request ------------------------------------------------

    def test_create_sends_to_first_signer(self):
        response = self.create_request(notify=[self.watcher])
        signing_request = SigningRequest.objects.get()
        self.assertRedirects(
            response, reverse('signing_detail', args=[signing_request.pk])
        )
        self.assertEqual(signing_request.file, filesystem.resolve_file('A/doc.pdf'))
        self.assertEqual(signing_request.status, SigningRequest.Status.IN_PROGRESS)
        self.assertEqual(
            [(s.user, s.status) for s in signing_request.signers.all()],
            [
                (self.signer1, Signer.Status.PENDING),
                (self.signer2, Signer.Status.WAITING),
            ],
        )
        self.assertEqual(list(signing_request.notify_users.all()), [self.watcher])
        self.assertEqual([m.to for m in mail.outbox], [['signer1@x.com']])
        sign_url = reverse('signing_sign', args=[signing_request.pk])
        self.assertIn(sign_url, mail.outbox[0].body)
        html, mimetype = mail.outbox[0].alternatives[0]
        self.assertEqual(mimetype, 'text/html')
        self.assertIn(sign_url, html)

    def test_sender_signing_first_gets_no_email(self):
        self.create_request(signers=[self.sender, self.signer1])
        self.assertEqual(mail.outbox, [])

    def test_create_requires_permission_and_folder_write(self):
        permission = Permission.objects.get(codename='request_signatures')
        no_permission = self.make_user('no_permission', [('/A', 'admin')])
        read_only = self.make_user('read_only', [('/A', 'read')])
        read_only.user_permissions.add(permission)
        no_folder = self.make_user('no_folder')
        no_folder.user_permissions.add(permission)
        for user in (no_permission, read_only, no_folder):
            with self.subTest(user=user.username):
                self.login(user)
                response = self.client.get(
                    reverse('signing_create'), {'path': 'A/doc.pdf'}
                )
                self.assertEqual(response.status_code, 403)

    def test_invalid_signer_lists_are_rejected(self):
        for signers in ([self.signer1, None], [self.signer1, self.signer1]):
            with self.subTest(signers=signers):
                response = self.create_request(signers=signers)
                self.assertEqual(response.status_code, 200)
        self.assertFalse(SigningRequest.objects.exists())

    def test_file_can_only_be_sent_once(self):
        self.create_request()
        response = self.create_request()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(SigningRequest.objects.count(), 1)

    def test_only_readable_pdfs_outside_the_archive_can_be_sent(self):
        self.make_file('A/notes.txt')
        self.make_file('A/broken.pdf', b'not really a pdf')
        self.make_file('A/locked.pdf', make_pdf(password='pw'))
        self.make_file('ARCHIVE/old.pdf', make_pdf())
        # A superuser, since other users have no access to the archive at all
        superuser = self.make_user('su', superuser=True)
        for path, error in [
            ('A/notes.txt', 'Only existing PDF files can be sent for signing.'),
            ('A/broken.pdf', 'This PDF file cannot be read.'),
            ('A/locked.pdf', 'Password-protected PDFs cannot be signed.'),
            ('ARCHIVE/old.pdf', 'Archived files cannot be sent for signing.'),
        ]:
            with self.subTest(path=path):
                response = self.create_request(source_path=path, actor=superuser)
                self.assertContains(response, error)
        self.assertFalse(SigningRequest.objects.exists())

    # ---- Who can see and sign ----------------------------------------------

    def test_only_the_pending_signer_can_sign(self):
        self.create_request()
        signing_request = SigningRequest.objects.get()
        detail_url = reverse('signing_detail', args=[signing_request.pk])
        # Participants are sent to the progress page and told why
        for user in (self.signer2, self.sender):
            with self.subTest(user=user.username):
                response = self.sign_as(user, signing_request)
                self.assertRedirects(response, detail_url)
        response = self.sign_as(self.outsider, signing_request)
        self.assertEqual(response.status_code, 404)
        self.assertFalse(
            signing_request.signers.filter(status=Signer.Status.SIGNED).exists()
        )

        # Nobody signs twice: not before the end, nor once it is complete
        self.sign_as(self.signer1, signing_request)
        self.assertRedirects(self.sign_as(self.signer1, signing_request), detail_url)
        self.sign_as(self.signer2, signing_request)
        self.assertRedirects(self.sign_as(self.signer2, signing_request), detail_url)
        self.assertEqual(signing_request.activities.filter(action='signed').count(), 2)

    def test_outsider_cannot_view(self):
        self.create_request(notify=[self.watcher])
        signing_request = SigningRequest.objects.get()
        for user, status in [(self.watcher, 200), (self.outsider, 404)]:
            with self.subTest(user=user.username):
                self.login(user)
                for name in ('signing_detail', 'signing_pdf'):
                    response = self.client.get(reverse(name, args=[signing_request.pk]))
                    self.assertEqual(response.status_code, status)

    def test_signing_list_tabs(self):
        self.create_request(notify=[self.watcher])
        signing_request = SigningRequest.objects.get()

        def listed(user, tab):
            self.login(user)
            response = self.client.get(reverse('signing_list'), {'tab': tab})
            # A tab the user doesn't have falls back to 'to_sign'
            return (
                response.context['tab'] == tab
                and signing_request in response.context['page'].object_list
            )

        for user, tab, expected in [
            (self.signer1, 'to_sign', True),
            (self.signer2, 'to_sign', False),  # Not their turn yet
            (self.sender, 'sent', True),
            (self.signer1, 'sent', False),
            (self.watcher, 'notified', True),
            (self.outsider, 'to_sign', False),
            (self.outsider, 'sent', False),
            (self.outsider, 'notified', False),
        ]:
            with self.subTest(user=user.username, tab=tab):
                self.assertEqual(listed(user, tab), expected)

        # The tab filters on signer1's row; the counts must still cover both
        self.login(self.signer1)
        response = self.client.get(reverse('signing_list'), {'tab': 'to_sign'})
        [listed_request] = response.context['page'].object_list
        self.assertEqual(
            (listed_request.signer_count, listed_request.signed_count), (2, 0)
        )

    # ---- Signatures --------------------------------------------------------

    def test_invalid_signatures_are_rejected(self):
        self.create_request()
        signing_request = SigningRequest.objects.get()
        for data, error in [
            (
                {'source': 'drawn', 'signature': make_signature(blank=True)},
                'Signature is empty.',
            ),
            (
                {
                    'source': 'uploaded',
                    'signature_file': SimpleUploadedFile('sig.png', b'not an image'),
                },
                'Invalid signature image.',
            ),
            ({'source': 'saved'}, 'You have no saved signature yet.'),
        ]:
            with self.subTest(source=data['source']):
                response = self.post_signature(self.signer1, signing_request, data)
                self.assertContains(response, error)
        self.assertEqual(
            self.signer_status(signing_request, self.signer1), Signer.Status.PENDING
        )

    def test_upload_removes_white_background(self):
        img = Image.new('RGB', (300, 100), 'white')
        ImageDraw.Draw(img).line((20, 50, 280, 60), fill='black', width=4)
        upload = io.BytesIO()
        img.save(upload, format='JPEG')
        self.create_request()
        signing_request = SigningRequest.objects.get()

        self.post_signature(
            self.signer1,
            signing_request,
            {
                'source': 'uploaded',
                'signature_file': SimpleUploadedFile(
                    'sig.jpg', upload.getvalue(), 'image/jpeg'
                ),
            },
        )

        signer = signing_request.signers.get(user=self.signer1)
        self.assertEqual(signer.status, Signer.Status.SIGNED)
        with signer.signature_image.open('rb') as f, Image.open(f) as saved:
            alpha = saved.getchannel('A')
            # The line is diagonal, so the cropped corners are paper
            self.assertEqual(alpha.getpixel((0, saved.height - 1)), 0)
            self.assertEqual(alpha.getextrema()[1], 255)

    def test_save_as_default(self):
        self.create_request(signers=[self.signer1])
        signing_request = SigningRequest.objects.get()
        self.post_signature(
            self.signer1,
            signing_request,
            {
                'source': 'drawn',
                'signature': make_signature(),
                'save_as_default': 'on',
            },
        )
        self.assertTrue(UserSignature.objects.filter(user=self.signer1).exists())

    def test_sign_with_saved_signature(self):
        signing_service.save_user_signature(
            self.signer1, signing_service.signature_from_data_url(make_signature())
        )
        self.create_request()
        signing_request = SigningRequest.objects.get()
        self.post_signature(self.signer1, signing_request, {'source': 'saved'})
        signer = signing_request.signers.get(user=self.signer1)
        self.assertEqual(signer.status, Signer.Status.SIGNED)
        # A copy, so replacing the default later leaves this signature alone
        self.assertNotEqual(
            signer.signature_image.name, self.signer1.saved_signature.image.name
        )

    # ---- Completing and writing back ---------------------------------------

    def test_signing_in_order_completes_and_replaces_original(self):
        self.create_request(notify=[self.watcher])
        signing_request = SigningRequest.objects.get()

        self.sign_as(self.signer1, signing_request)
        self.assertEqual(
            self.signer_status(signing_request, self.signer2), Signer.Status.PENDING
        )
        self.sign_as(self.signer2, signing_request)

        signing_request.refresh_from_db()
        self.assertEqual(signing_request.status, SigningRequest.Status.COMPLETED)
        signed = self.read('A/doc.pdf')
        with signing_request.signed_file.open('rb') as f:
            self.assertEqual(signed, f.read())
        # The row keeps the size of what is now on disk
        self.assertEqual(filesystem.resolve_file('A/doc.pdf').size, len(signed))
        # Original page plus the signature table page
        self.assertEqual(len(PdfReader(io.BytesIO(signed)).pages), 2)
        self.assertTrue(FileActivity.objects.filter(activity_type='sign').exists())
        self.assertEqual(
            signing_request.activities.get(action='completed').detail,
            {'written_back': True},
        )
        # signer2 completed it, so is not emailed
        self.assertEqual(
            sorted(mail.outbox[-1].to),
            ['sender@x.com', 'signer1@x.com', 'watcher@x.com'],
        )

    def test_each_signature_is_stamped_before_completion(self):
        self.create_request()
        signing_request = SigningRequest.objects.get()

        self.sign_as(self.signer1, signing_request)

        signing_request.refresh_from_db()
        self.assertEqual(signing_request.status, SigningRequest.Status.IN_PROGRESS)
        # The next signer sees a copy with signer1's signature table page
        with signing_request.signed_file.open('rb') as f:
            self.assertEqual(len(PdfReader(f).pages), 2)
        # The original is only replaced once everyone has signed
        self.assertEqual(self.read('A/doc.pdf'), self.original)
        self.assertEqual(signing_request.signed_sha, '')

    def test_changed_original_is_not_replaced(self):
        self.create_request(signers=[self.signer1])
        signing_request = SigningRequest.objects.get()
        changed = make_pdf(pages=3)
        self.overwrite('A/doc.pdf', changed)

        self.sign_as(self.signer1, signing_request)

        signing_request.refresh_from_db()
        self.assertEqual(signing_request.status, SigningRequest.Status.COMPLETED)
        self.assertEqual(self.read('A/doc.pdf'), changed)
        self.assertEqual(
            signing_request.activities.get(action='completed').detail,
            {'written_back': False, 'reason': 'source_modified'},
        )

    def test_missing_original_is_not_written_back(self):
        # e.g. removed from the shared folder outside the site
        self.create_request(signers=[self.signer1])
        signing_request = SigningRequest.objects.get()
        path = filesystem.resolve_file('A/doc.pdf').file.path
        os.remove(path)

        self.sign_as(self.signer1, signing_request)

        signing_request.refresh_from_db()
        self.assertEqual(signing_request.status, SigningRequest.Status.COMPLETED)
        self.assertFalse(os.path.exists(path))
        self.assertEqual(
            signing_request.activities.get(action='completed').detail,
            {'written_back': False, 'reason': 'source_missing'},
        )

    # ---- The file while it is in signing -----------------------------------

    def test_sent_file_and_its_folders_cannot_be_deleted(self):
        self.create_request()
        self.make_dir('A/sub')
        self.login(self.make_user('folder_admin', [('/', 'admin')]))
        for path in ('A/doc.pdf', 'A'):
            with self.subTest(path=path):
                response = self.post_json(reverse('delete_file'), {'path': path})
                self.assertEqual(response.status_code, 403)
                self.assertIn('signing', response.json()['error'])
        self.assertIsNotNone(filesystem.resolve_file('A/doc.pdf'))
        # Other folders are not locked
        response = self.post_json(reverse('delete_file'), {'path': 'A/sub'})
        self.assertEqual(response.status_code, 200)

    def test_request_follows_a_renamed_file(self):
        self.create_request()
        signing_request = SigningRequest.objects.get()
        self.login(self.make_user('folder_admin', [('/', 'admin')]))
        for old_path, new_name in (('A/doc.pdf', 'new.pdf'), ('A', 'B')):
            with self.subTest(old_path=old_path):
                response = self.post_json(
                    reverse('rename_file'), {'old_path': old_path, 'new_name': new_name}
                )
                self.assertEqual(response.status_code, 200)
        self.assertEqual(signing_request.file, filesystem.resolve_file('B/new.pdf'))

        self.sign_as(self.signer1, signing_request)
        self.sign_as(self.signer2, signing_request)

        signing_request.refresh_from_db()
        self.assertEqual(
            signing_request.activities.get(action='completed').detail,
            {'written_back': True},
        )
        self.assertNotEqual(self.read('B/new.pdf'), self.original)

    def test_request_follows_a_moved_file(self):
        self.create_request()
        signing_request = SigningRequest.objects.get()
        # Into a folder the signers can't open, renamed as doc.pdf is taken there
        self.make_file('Private/doc.pdf')
        filesystem.move_file(signing_request.file, filesystem.resolve_folder('Private'))
        self.assertEqual(
            signing_request.file, filesystem.resolve_file('Private/doc_1.pdf')
        )

        self.sign_as(self.signer1, signing_request)
        self.sign_as(self.signer2, signing_request)

        signing_request.refresh_from_db()
        self.assertEqual(
            signing_request.activities.get(action='completed').detail,
            {'written_back': True},
        )
        self.assertNotEqual(self.read('Private/doc_1.pdf'), self.original)

    # ---- Admin reset -------------------------------------------------------

    def reset(self, signing_request):
        self.login(self.make_user('admin', superuser=True))
        data = {
            'action': 'reset_signing',
            '_selected_action': [signing_request.pk],
            'post': 'yes',  # Skip the confirmation page
        }
        return self.client.post(
            reverse('admin:filemanager_signingrequest_changelist'), data
        )

    def test_reset_in_progress_request_unlocks_file(self):
        self.create_request()
        self.reset(SigningRequest.objects.get())
        self.assertFalse(SigningRequest.objects.exists())
        self.assertFalse(Signer.objects.exists())
        file = filesystem.resolve_file('A/doc.pdf')
        self.assertFalse(signing_service.is_locked(file))
        self.assertEqual(self.read('A/doc.pdf'), self.original)

    def test_reset_completed_request_restores_original(self):
        self.create_request(signers=[self.signer1])
        signing_request = SigningRequest.objects.get()
        self.sign_as(self.signer1, signing_request)
        self.assertNotEqual(self.read('A/doc.pdf'), self.original)

        self.reset(signing_request)

        self.assertFalse(SigningRequest.objects.exists())
        self.assertEqual(self.read('A/doc.pdf'), self.original)
        self.assertEqual(filesystem.resolve_file('A/doc.pdf').size, len(self.original))

    def test_reset_leaves_file_changed_after_signing(self):
        self.create_request(signers=[self.signer1])
        signing_request = SigningRequest.objects.get()
        self.sign_as(self.signer1, signing_request)
        changed = make_pdf(pages=3)
        self.overwrite('A/doc.pdf', changed)

        self.reset(signing_request)

        self.assertFalse(SigningRequest.objects.exists())
        self.assertEqual(self.read('A/doc.pdf'), changed)

    # ---- Manual placement --------------------------------------------------

    def place_and_send(self, signing_request, boxes):
        self.login(self.sender)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse('signing_fields', args=[signing_request.pk]),
                {'boxes': json.dumps(boxes)},
            )

    def signature_box(self, signer, **overrides):
        box = {
            'signer': signer.pk, 'field_type': 'signature', 'page': 1,
            'x': 0.1, 'y': 0.8, 'width': 0.3, 'height': 0.1,
        }  # fmt: skip
        box.update(overrides)
        return box

    def test_manual_placement_saves_a_draft_without_sending(self):
        response = self.create_request(placement_mode='manual')
        signing_request = SigningRequest.objects.get()
        self.assertRedirects(
            response, reverse('signing_fields', args=[signing_request.pk])
        )
        self.assertEqual(signing_request.status, SigningRequest.Status.DRAFT)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(signing_service.is_locked(signing_request.file))

    def test_draft_is_only_visible_to_its_creator(self):
        self.create_request(placement_mode='manual')
        signing_request = SigningRequest.objects.get()
        self.login(self.signer1)
        for name in ('signing_fields', 'signing_detail'):
            with self.subTest(view=name):
                response = self.client.get(reverse(name, args=[signing_request.pk]))
                self.assertEqual(response.status_code, 404)

    def test_send_requires_a_signature_box_for_every_signer(self):
        self.create_request(placement_mode='manual')
        signing_request = SigningRequest.objects.get()
        signer1 = signing_request.signers.get(user=self.signer1)

        response = self.place_and_send(signing_request, [self.signature_box(signer1)])

        self.assertContains(response, 'Place a signature box for every signer.')
        signing_request.refresh_from_db()
        self.assertEqual(signing_request.status, SigningRequest.Status.DRAFT)
        self.assertEqual(mail.outbox, [])

    def test_signer_can_sign_in_several_places(self):
        self.overwrite('A/doc.pdf', make_pdf(pages=2))
        self.create_request(placement_mode='manual', signers=[self.signer1])
        signing_request = SigningRequest.objects.get()
        signer1 = signing_request.signers.get()
        self.place_and_send(
            signing_request,
            [self.signature_box(signer1), self.signature_box(signer1, page=2)],
        )
        self.assertEqual(signer1.fields.count(), 2)

        self.sign_as(self.signer1, signing_request)

        signing_request.refresh_from_db()
        self.assertEqual(signing_request.status, SigningRequest.Status.COMPLETED)
        # The one signature is stamped in both boxes
        pages = PdfReader(io.BytesIO(self.read('A/doc.pdf'))).pages
        self.assertEqual([len(page.images) for page in pages], [1, 1])

    def test_signer_can_date_in_several_places(self):
        self.overwrite('A/doc.pdf', make_pdf(pages=2))
        self.create_request(placement_mode='manual', signers=[self.signer1])
        signing_request = SigningRequest.objects.get()
        signer1 = signing_request.signers.get()
        self.place_and_send(
            signing_request,
            [
                self.signature_box(signer1),
                self.signature_box(signer1, field_type='date', y=0.1),
                self.signature_box(signer1, field_type='date', page=2, y=0.1),
            ],
        )

        self.sign_as(self.signer1, signing_request)

        signing_request.refresh_from_db()
        self.assertEqual(signing_request.status, SigningRequest.Status.COMPLETED)
        # The signing date is printed in both boxes
        signer1.refresh_from_db()
        date = localtime(signer1.signed_at).strftime('%Y-%m-%d')
        pages = PdfReader(io.BytesIO(self.read('A/doc.pdf'))).pages
        self.assertIn(date, pages[0].extract_text())
        self.assertIn(date, pages[1].extract_text())

    def test_comment_box_is_one_per_signer(self):
        self.create_request(placement_mode='manual', signers=[self.signer1])
        signing_request = SigningRequest.objects.get()
        signer1 = signing_request.signers.get()
        box = self.signature_box(signer1, field_type='comment', y=0.1)

        with self.assertRaisesMessage(ValidationError, 'Invalid signature box.'):
            signing_service.save_fields(
                signing_request, [self.signature_box(signer1), box, box]
            )

        self.assertFalse(signer1.fields.exists())

    def test_box_outside_the_page_is_rejected(self):
        self.create_request(placement_mode='manual', signers=[self.signer1])
        signing_request = SigningRequest.objects.get()
        signer1 = signing_request.signers.get()
        for box in [
            self.signature_box(signer1, x=0.9),  # Runs off the right edge
            self.signature_box(signer1, page=2),  # The PDF has one page
        ]:
            with self.subTest(box=box):
                response = self.place_and_send(signing_request, [box])
                self.assertContains(response, 'outside the page')

    def test_send_is_blocked_if_the_file_changed_after_the_draft(self):
        self.create_request(placement_mode='manual', signers=[self.signer1])
        signing_request = SigningRequest.objects.get()
        self.overwrite('A/doc.pdf', make_pdf(pages=2))

        response = self.place_and_send(
            signing_request, [self.signature_box(signing_request.signers.get())]
        )

        self.assertContains(
            response, 'The file has changed since this draft was saved.'
        )
        signing_request.refresh_from_db()
        self.assertEqual(signing_request.status, SigningRequest.Status.DRAFT)

    def test_manual_signing_stamps_the_pages_without_a_table(self):
        self.create_request(placement_mode='manual')
        signing_request = SigningRequest.objects.get()
        signer1 = signing_request.signers.get(user=self.signer1)
        signer2 = signing_request.signers.get(user=self.signer2)
        date_box = self.signature_box(
            signer2, field_type='date', x=0.5, y=0.92, width=0.2, height=0.05
        )
        self.place_and_send(
            signing_request,
            [
                self.signature_box(signer1),
                self.signature_box(signer2, x=0.5),
                date_box,
            ],
        )
        self.assertEqual(mail.outbox[0].to, ['signer1@x.com'])

        self.sign_as(self.signer1, signing_request)
        self.sign_as(self.signer2, signing_request)

        signing_request.refresh_from_db()
        self.assertEqual(signing_request.status, SigningRequest.Status.COMPLETED)
        signed = self.read('A/doc.pdf')
        self.assertNotEqual(signed, self.original)
        # Signatures go on the existing page; no signature table is appended
        self.assertEqual(len(PdfReader(io.BytesIO(signed)).pages), 1)

    SHARED_BOX = {
        'field_type': 'shared_comment', 'page': 1,
        'x': 0.1, 'y': 0.3, 'width': 0.8, 'height': 0.2,
    }  # fmt: skip

    def send_with_comment_boxes(self, own=False, shared=False):
        """A manual request where signer2 has their own comment box if own, and
        there is a shared comment box if shared."""
        self.create_request(placement_mode='manual')
        signing_request = SigningRequest.objects.get()
        signer1 = signing_request.signers.get(user=self.signer1)
        signer2 = signing_request.signers.get(user=self.signer2)
        boxes = [self.signature_box(signer1), self.signature_box(signer2, x=0.5)]
        if own:
            boxes.append(self.own_comment_box(signer2))
        if shared:
            boxes.append(self.SHARED_BOX)
        self.place_and_send(signing_request, boxes)
        return signing_request

    def own_comment_box(self, signer):
        return self.signature_box(
            signer, field_type='comment', y=0.55, width=0.8, height=0.2
        )

    def sign_directly(self, user, signing_request, comment):
        """sign() itself, so a refusal comes back as a ValidationError."""
        return signing_service.sign(
            signing_request=signing_request,
            actor=user,
            signature_png=base64.b64decode(make_signature().split(',', 1)[1]),
            comment=comment,
        )

    def sign_with_comment(self, user, signing_request, comment):
        return self.post_signature(
            user,
            signing_request,
            {'source': 'drawn', 'signature': make_signature(), 'comment': comment},
        )

    def test_only_one_shared_comment_box(self):
        signing_request = self.send_with_comment_boxes(shared=True)
        self.assertEqual(signing_request.shared_comment_field.width, 0.8)
        # Everyone comments in it
        for signer in signing_request.signers.all():
            self.assertEqual(signing_service.comment_box(signer), 'shared')

        SigningRequest.objects.all().delete()
        self.create_request(placement_mode='manual')
        with self.assertRaisesMessage(ValidationError, 'Invalid signature box.'):
            signing_service.save_fields(
                SigningRequest.objects.get(), [self.SHARED_BOX, self.SHARED_BOX]
            )

    def test_own_and_shared_comment_boxes_do_not_mix(self):
        self.create_request(placement_mode='manual')
        signing_request = SigningRequest.objects.get()
        signer2 = signing_request.signers.get(user=self.signer2)

        with self.assertRaisesMessage(ValidationError, 'not both'):
            signing_service.save_fields(
                signing_request, [self.own_comment_box(signer2), self.SHARED_BOX]
            )

    def test_shared_box_names_whose_comment_it_is(self):
        signing_request = self.send_with_comment_boxes(shared=True)

        self.sign_with_comment(self.signer1, signing_request, 'Checked page 1')
        self.sign_with_comment(self.signer2, signing_request, 'Agreed')

        text = PdfReader(io.BytesIO(self.read('A/doc.pdf'))).pages[0].extract_text()
        self.assertIn(f'{display_name(self.signer1)}: Checked page 1', text)
        self.assertIn(f'{display_name(self.signer2)}: Agreed', text)

    def test_own_box_holds_just_the_comment(self):
        signing_request = self.send_with_comment_boxes(own=True)
        signer2 = signing_request.signers.get(user=self.signer2)
        self.assertEqual(signing_service.comment_box(signer2), 'own')

        self.sign_as(self.signer1, signing_request)
        # Browsers send a textarea's line breaks as \r\n
        self.sign_with_comment(self.signer2, signing_request, 'Fix item 3\r\n第三項')

        signing_request.refresh_from_db()
        self.assertEqual(signing_request.status, SigningRequest.Status.COMPLETED)
        text = PdfReader(io.BytesIO(self.read('A/doc.pdf'))).pages[0].extract_text()
        # Line breaks and Chinese included, and no name
        self.assertIn('Fix item 3\n第三項', text)
        self.assertNotIn(f'{display_name(self.signer2)}:', text)

    def test_comment_shrinks_to_fit_its_box(self):
        signing_request = self.send_with_comment_boxes(own=True)
        signer2 = signing_request.signers.get(user=self.signer2)

        self.assertEqual(
            signing_service.comment_fit(signing_request, signer2, 'OK'),
            (signing_service.COMMENT_MAX_SIZE, True),
        )
        size, fits = signing_service.comment_fit(signing_request, signer2, '測' * 50)
        self.assertTrue(fits)
        self.assertLess(size, signing_service.COMMENT_MAX_SIZE)
        self.assertEqual(
            signing_service.comment_fit(signing_request, signer2, '測' * 500),
            (signing_service.COMMENT_MIN_SIZE, False),
        )

    def test_comment_too_long_for_its_box_is_rejected(self):
        signing_request = self.send_with_comment_boxes(own=True)
        self.sign_as(self.signer1, signing_request)

        # Even at the smallest size it runs past the bottom of the box
        with self.assertRaisesMessage(ValidationError, 'too long to fit in its box'):
            self.sign_directly(self.signer2, signing_request, '測' * 500)
        self.assertEqual(
            self.signer_status(signing_request, self.signer2), Signer.Status.PENDING
        )

    def test_shared_box_counts_the_comments_already_in_it(self):
        signing_request = self.send_with_comment_boxes(shared=True)
        # Three of the four lines the box holds at the smallest size
        comment = '測' * 50

        self.sign_directly(self.signer1, signing_request, comment)
        # The same comment fitted on its own, but not below the first one
        with self.assertRaisesMessage(ValidationError, 'too long to fit in its box'):
            self.sign_directly(self.signer2, signing_request, comment)

    def test_comment_needs_a_comment_box(self):
        # Auto placement has no boxes, so no comment box either
        self.create_request()
        signing_request = SigningRequest.objects.get()

        with self.assertRaisesMessage(
            ValidationError, 'There is no comment box for you'
        ):
            self.sign_directly(self.signer1, signing_request, 'Hello')
        self.assertEqual(
            self.signer_status(signing_request, self.signer1), Signer.Status.PENDING
        )

    def emails_to_sender(self):
        return [m for m in mail.outbox if 'sender@x.com' in m.to]

    def test_sender_is_emailed_a_comment_right_away(self):
        signing_request = self.send_with_comment_boxes(shared=True)
        mail.outbox = []

        with self.captureOnCommitCallbacks(execute=True):
            self.sign_directly(self.signer1, signing_request, 'Check page 2')

        to_sender = self.emails_to_sender()
        self.assertEqual(len(to_sender), 1)
        self.assertIn('Check page 2', to_sender[0].body)

    def test_last_comment_comes_in_the_completed_email(self):
        signing_request = self.send_with_comment_boxes(shared=True)
        mail.outbox = []

        # No comment, no notice
        with self.captureOnCommitCallbacks(execute=True):
            self.sign_directly(self.signer1, signing_request, '')
        self.assertEqual(self.emails_to_sender(), [])

        # One email, not a comment notice as well
        with self.captureOnCommitCallbacks(execute=True):
            self.sign_directly(self.signer2, signing_request, 'Agreed')
        to_sender = self.emails_to_sender()
        self.assertEqual(len(to_sender), 1)
        self.assertIn('fully signed', to_sender[0].subject)
        self.assertIn('Agreed', to_sender[0].body)

    def test_sender_who_signs_last_still_gets_the_completed_email(self):
        # Even as the only signer, to keep as a record
        self.create_request(signers=[self.sender])
        self.sign_as(self.sender, SigningRequest.objects.get())

        self.assertEqual([m.to for m in mail.outbox], [['sender@x.com']])
        self.assertIn('fully signed', mail.outbox[0].subject)

    def test_sender_is_not_told_of_their_own_comment(self):
        self.create_request(signers=[self.sender, self.signer1])
        signer = SigningRequest.objects.get().signers.get(user=self.sender)
        signer.comment = 'Note to self'

        notifications.notify_signing_comment(signer)

        self.assertEqual(mail.outbox, [])

    def test_delete_draft_frees_the_file(self):
        self.create_request(placement_mode='manual')
        signing_request = SigningRequest.objects.get()
        self.client.post(reverse('signing_delete', args=[signing_request.pk]))
        self.assertFalse(SigningRequest.objects.exists())
        # The file can be sent for signing again
        self.create_request()
        self.assertTrue(SigningRequest.objects.exists())

    def test_deleting_the_file_or_its_folder_deletes_the_draft(self):
        folder_admin = self.make_user('folder_admin', [('/', 'admin')])
        for path in ('A/doc.pdf', 'A'):
            with self.subTest(path=path):
                if filesystem.resolve_file('A/doc.pdf') is None:
                    self.make_file('A/doc.pdf', self.original)
                self.create_request(placement_mode='manual')

                self.login(folder_admin)
                response = self.post_json(reverse('delete_file'), {'path': path})

                self.assertEqual(response.status_code, 200)
                self.assertFalse(SigningRequest.objects.exists())

    # ---- Reminders ---------------------------------------------------------

    def remind(self):
        call_command('send_signing_reminders', stdout=io.StringIO())

    def age_turn(self, signing_request, **delta):
        # Move the start of the current turn back in time
        signing_request.signers.filter(status=Signer.Status.PENDING).update(
            activated_at=datetime.now(timezone.utc) - timedelta(**delta)
        )

    def test_reminder_goes_to_the_pending_signer_after_a_day(self):
        self.create_request()
        signing_request = SigningRequest.objects.get()
        self.age_turn(signing_request, days=1, minutes=1)
        mail.outbox = []

        self.remind()

        # Only signer1, whose turn it is; signer2 is still waiting for theirs
        self.assertEqual([m.to for m in mail.outbox], [['signer1@x.com']])
        self.assertIn('still waiting', mail.outbox[0].subject)

    def test_later_signers_wait_from_the_previous_signature(self):
        self.create_request()
        signing_request = SigningRequest.objects.get()
        # signer1 took days, but only just signed: signer2's turn just began
        self.age_turn(signing_request, days=5)
        self.sign_as(self.signer1, signing_request)
        mail.outbox = []

        self.remind()
        self.assertEqual(mail.outbox, [])

        self.age_turn(signing_request, days=1, minutes=1)
        self.remind()
        self.assertEqual([m.to for m in mail.outbox], [['signer2@x.com']])

    def test_no_reminder_too_soon_or_to_a_deactivated_signer(self):
        self.create_request()
        signing_request = SigningRequest.objects.get()
        mail.outbox = []

        self.age_turn(signing_request, hours=23)
        self.remind()
        self.assertEqual(mail.outbox, [])

        # A deactivated signer cannot sign; an admin has to replace them
        self.age_turn(signing_request, days=1, minutes=1)
        self.signer1.is_active = False
        self.signer1.save()
        self.remind()
        self.assertEqual(mail.outbox, [])

    # ---- Escalation --------------------------------------------------------

    # When the late signer's turn began; the tests pass in the time from there
    SENT = datetime(2026, 1, 5, 8, tzinfo=timezone.utc)

    def make_late_request(self):
        """A request that has waited for signer1 since SENT."""
        self.create_request()
        mail.outbox = []
        signing_request = SigningRequest.objects.get()
        signing_request.signers.filter(user=self.signer1).update(activated_at=self.SENT)
        return signing_request

    def make_supervisor(self, username, subordinate):
        user = self.make_user(username)
        user.email = f'{username}@x.com'
        user.save()
        UserProfile.objects.filter(user=subordinate).update(supervisor=user)
        return user

    def escalate(self, **after_sent):
        """Send the escalations due this long after SENT and return who got one."""
        mail.outbox = []
        signing_service.send_escalations(self.SENT + timedelta(**after_sent))
        return [m.to for m in mail.outbox]

    def escalate_without_mail_server(self, **after_sent):
        with (
            mock.patch.object(EmailMultiAlternatives, 'send', side_effect=OSError),
            self.assertLogs('filemanager.emails', 'ERROR'),
        ):
            self.escalate(**after_sent)

    # When a supervisor is told

    def test_supervisor_is_not_told_just_before_three_days(self):
        self.make_supervisor('boss', self.signer1)
        self.make_late_request()

        recipients = self.escalate(days=3, seconds=-1)

        self.assertEqual(recipients, [])

    def test_supervisor_is_told_at_exactly_three_days(self):
        self.make_supervisor('boss', self.signer1)
        self.make_late_request()

        recipients = self.escalate(days=3)

        self.assertEqual(recipients, [['boss@x.com']])

    def test_supervisor_is_not_told_again_by_a_second_run(self):
        self.make_supervisor('boss', self.signer1)
        self.make_late_request()
        self.escalate(days=3)

        recipients = self.escalate(days=3)

        self.assertEqual(recipients, [])

    def test_very_late_signer_is_escalated_one_level_at_a_time(self):
        boss = self.make_supervisor('boss', self.signer1)
        self.make_supervisor('director', boss)
        self.make_late_request()

        recipients = self.escalate(days=30)

        self.assertEqual(recipients, [['boss@x.com']])

    def test_next_level_is_not_told_before_three_more_days(self):
        boss = self.make_supervisor('boss', self.signer1)
        self.make_supervisor('director', boss)
        self.make_late_request()
        self.escalate(days=3)

        recipients = self.escalate(days=5)

        self.assertEqual(recipients, [])

    def test_next_level_is_told_after_three_more_days(self):
        boss = self.make_supervisor('boss', self.signer1)
        self.make_supervisor('director', boss)
        self.make_late_request()
        self.escalate(days=3)

        recipients = self.escalate(days=6)

        self.assertEqual(recipients, [['director@x.com']])

    def test_no_one_is_told_after_the_top_supervisor(self):
        self.make_supervisor('boss', self.signer1)
        self.make_late_request()
        self.escalate(days=3)

        recipients = self.escalate(days=6)

        self.assertEqual(recipients, [])

    def test_sent_escalations_are_recorded_with_level_and_time(self):
        boss = self.make_supervisor('boss', self.signer1)
        director = self.make_supervisor('director', boss)
        self.make_late_request()
        self.escalate(days=3)

        self.escalate(days=6)

        records = SigningEscalation.objects.values_list('level', 'recipient', 'sent_at')
        self.assertEqual(
            list(records),
            [
                (1, boss.pk, self.SENT + timedelta(days=3)),
                (2, director.pk, self.SENT + timedelta(days=6)),
            ],
        )

    def test_daily_job_sends_reminders_and_escalations(self):
        self.make_supervisor('boss', self.signer1)
        self.make_late_request()

        self.remind()

        self.assertEqual(
            [m.to for m in mail.outbox], [['signer1@x.com'], ['boss@x.com']]
        )

    # Who is told

    def test_signer_who_has_signed_is_not_escalated(self):
        self.make_supervisor('boss', self.signer1)
        signing_request = self.make_late_request()
        self.sign_as(self.signer1, signing_request)

        recipients = self.escalate(days=3)

        self.assertEqual(recipients, [])

    def test_next_signers_wait_starts_from_the_previous_signature(self):
        signing_request = self.make_late_request()

        self.sign_as(self.signer1, signing_request)

        first, second = signing_request.signers.all()
        self.assertEqual(second.activated_at, first.signed_at)

    def test_signer_without_a_supervisor_is_not_escalated(self):
        # e.g. a vessel account; the sender's supervisor is not told either
        self.make_supervisor('boss', self.sender)
        self.make_late_request()

        recipients = self.escalate(days=30)

        self.assertEqual(recipients, [])

    def test_no_one_is_told_at_three_days_if_the_supervisor_left(self):
        boss = self.make_supervisor('boss', self.signer1)
        self.make_supervisor('director', boss)
        User.objects.filter(pk=boss.pk).update(is_active=False)
        self.make_late_request()

        recipients = self.escalate(days=3)

        self.assertEqual(recipients, [])

    def test_next_level_is_told_at_six_days_if_the_supervisor_left(self):
        boss = self.make_supervisor('boss', self.signer1)
        self.make_supervisor('director', boss)
        User.objects.filter(pk=boss.pk).update(is_active=False)
        self.make_late_request()

        recipients = self.escalate(days=6)

        self.assertEqual(recipients, [['director@x.com']])

    def test_no_one_is_told_at_three_days_if_the_supervisor_has_no_email(self):
        boss = self.make_supervisor('boss', self.signer1)
        self.make_supervisor('director', boss)
        User.objects.filter(pk=boss.pk).update(email='')
        self.make_late_request()

        recipients = self.escalate(days=3)

        self.assertEqual(recipients, [])

    def test_next_level_is_told_at_six_days_if_the_supervisor_has_no_email(self):
        boss = self.make_supervisor('boss', self.signer1)
        self.make_supervisor('director', boss)
        User.objects.filter(pk=boss.pk).update(email='')
        self.make_late_request()

        recipients = self.escalate(days=6)

        self.assertEqual(recipients, [['director@x.com']])

    def test_deactivated_signer_is_still_escalated(self):
        # They cannot sign, so the document is stuck until they are replaced
        self.make_supervisor('boss', self.signer1)
        self.make_late_request()
        User.objects.filter(pk=self.signer1.pk).update(is_active=False)

        recipients = self.escalate(days=3)

        self.assertEqual(recipients, [['boss@x.com']])

    # When the email cannot be sent

    def test_failed_escalation_is_left_unsent(self):
        boss = self.make_supervisor('boss', self.signer1)
        self.make_late_request()

        self.escalate_without_mail_server(days=3)

        escalation = SigningEscalation.objects.get()
        self.assertEqual((escalation.level, escalation.recipient), (1, boss))
        self.assertIsNone(escalation.sent_at)

    def test_failed_escalation_is_sent_again_by_the_next_run(self):
        boss = self.make_supervisor('boss', self.signer1)
        self.make_supervisor('director', boss)
        self.make_late_request()
        self.escalate_without_mail_server(days=3)

        recipients = self.escalate(days=4)

        self.assertEqual(recipients, [['boss@x.com']])
        # On the same record: there is still only one
        escalation = SigningEscalation.objects.get()
        self.assertEqual(escalation.sent_at, self.SENT + timedelta(days=4))

    # What a supervisor may open

    def test_supervisor_cannot_view_the_request_before_being_told(self):
        boss = self.make_supervisor('boss', self.signer1)
        signing_request = self.make_late_request()
        self.login(boss)

        response = self.client.get(reverse('signing_detail', args=[signing_request.pk]))

        self.assertEqual(response.status_code, 404)

    def test_supervisor_cannot_view_the_request_if_the_email_failed(self):
        boss = self.make_supervisor('boss', self.signer1)
        signing_request = self.make_late_request()
        self.escalate_without_mail_server(days=3)
        self.login(boss)

        response = self.client.get(reverse('signing_detail', args=[signing_request.pk]))

        self.assertEqual(response.status_code, 404)

    def test_told_supervisor_can_view_the_request(self):
        boss = self.make_supervisor('boss', self.signer1)
        signing_request = self.make_late_request()
        self.escalate(days=3)
        self.login(boss)

        response = self.client.get(reverse('signing_detail', args=[signing_request.pk]))

        self.assertEqual(response.status_code, 200)

    def test_told_supervisor_can_open_the_pdf(self):
        boss = self.make_supervisor('boss', self.signer1)
        signing_request = self.make_late_request()
        self.escalate(days=3)
        self.login(boss)

        response = self.client.get(reverse('signing_pdf', args=[signing_request.pk]))

        self.assertEqual(self.read_response(response), self.original)

    def test_told_supervisor_cannot_sign_for_the_signer(self):
        boss = self.make_supervisor('boss', self.signer1)
        signing_request = self.make_late_request()
        self.escalate(days=3)

        response = self.sign_as(boss, signing_request)

        self.assertRedirects(
            response, reverse('signing_detail', args=[signing_request.pk])
        )
        self.assertEqual(
            self.signer_status(signing_request, self.signer1), Signer.Status.PENDING
        )

    # The admin's list of escalations

    def list_in_admin(self, sent):
        self.login(self.make_user('admin', superuser=True))
        response = self.client.get(
            reverse('admin:filemanager_signingescalation_changelist'), {'sent': sent}
        )
        return list(response.context['cl'].queryset)

    def test_admin_lists_failed_escalations_as_not_sent(self):
        self.make_supervisor('boss', self.signer1)
        self.make_late_request()
        self.escalate_without_mail_server(days=3)

        listed = self.list_in_admin('no')

        self.assertEqual(listed, [SigningEscalation.objects.get()])

    def test_admin_leaves_out_failed_escalations_once_signed(self):
        self.make_supervisor('boss', self.signer1)
        signing_request = self.make_late_request()
        self.escalate_without_mail_server(days=3)
        self.sign_as(self.signer1, signing_request)

        listed = self.list_in_admin('no')

        self.assertEqual(listed, [])

    def test_admin_lists_sent_escalations_as_sent(self):
        self.make_supervisor('boss', self.signer1)
        self.make_late_request()
        self.escalate(days=3)

        listed = self.list_in_admin('yes')

        self.assertEqual(listed, [SigningEscalation.objects.get()])

    # An admin replacing a signer

    def replace_signer(self, signing_request, order, user):
        first, second = signing_request.signers.all()
        self.login(self.make_user('admin', superuser=True))
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse(
                    'admin:filemanager_signingrequest_change',
                    args=[signing_request.pk],
                ),
                {
                    'placement_mode': signing_request.placement_mode,
                    'status': signing_request.status,
                    'signers-TOTAL_FORMS': 2,
                    'signers-INITIAL_FORMS': 2,
                    'signers-0-id': first.pk,
                    'signers-0-signing_request': signing_request.pk,
                    'signers-0-user': first.user_id,
                    'signers-1-id': second.pk,
                    'signers-1-signing_request': signing_request.pk,
                    'signers-1-user': second.user_id,
                    'activities-TOTAL_FORMS': 0,
                    'activities-INITIAL_FORMS': 0,
                    # Last, so it takes the place of the one above
                    f'signers-{order - 1}-user': user.pk,
                },
            )

    def test_replacing_the_current_signer_starts_the_wait_over(self):
        self.make_supervisor('boss', self.signer1)
        signing_request = self.make_late_request()
        self.escalate(days=3)

        self.replace_signer(signing_request, order=1, user=self.watcher)

        signer = signing_request.signers.get(signing_order=1)
        self.assertEqual(signer.user, self.watcher)
        self.assertGreater(signer.activated_at, self.SENT)
        self.assertFalse(signer.escalations.exists())

    def test_replacing_the_current_signer_tells_both_people(self):
        signing_request = self.make_late_request()

        self.replace_signer(signing_request, order=1, user=self.watcher)

        self.assertEqual(
            [m.to for m in mail.outbox], [['watcher@x.com'], ['signer1@x.com']]
        )

    def test_replaced_signer_who_left_is_not_told(self):
        signing_request = self.make_late_request()
        User.objects.filter(pk=self.signer1.pk).update(is_active=False)

        self.replace_signer(signing_request, order=1, user=self.watcher)

        self.assertEqual([m.to for m in mail.outbox], [['watcher@x.com']])

    def test_replaced_signer_without_an_email_is_not_told(self):
        signing_request = self.make_late_request()
        User.objects.filter(pk=self.signer1.pk).update(email='')

        self.replace_signer(signing_request, order=1, user=self.watcher)

        self.assertEqual([m.to for m in mail.outbox], [['watcher@x.com']])

    def test_replacing_a_later_signer_tells_no_one_yet(self):
        signing_request = self.make_late_request()

        self.replace_signer(signing_request, order=2, user=self.watcher)

        signer = signing_request.signers.get(signing_order=2)
        self.assertEqual((signer.user, signer.activated_at), (self.watcher, None))
        self.assertEqual(mail.outbox, [])
