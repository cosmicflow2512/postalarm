import io
import json
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch

import postalarm as pa


URL = 'https://gbatemp.net/threads/example.123456/'


def attachment(number=1, name='release.zip'):
    return {'url': f'https://gbatemp.net/attachments/{name.replace(".", "-")}.{number}/',
            'metadata': [name]}


def thread(*attachments):
    return {'url': URL, 'title': 'Example', 'posts': [{'id': '10', 'attachments': list(attachments)}]}


class AttachmentTests(unittest.TestCase):
    def setUp(self):
        self.db = pa.database(':memory:')
        self.temp = tempfile.TemporaryDirectory()
        self.cfg = {'data': Path(self.temp.name), 'gbatemp': {
            'urls': [URL], 'download_attachments': True, 'attachment_backfill': False,
            'attachment_max_bytes': 1024, 'drive_folder_id': 'root'}}

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def queue(self, *attachments):
        pa.gbatemp_queue_attachments(self.db, self.cfg, thread(*attachments))

    def states(self):
        return self.db.execute('SELECT status, drive_id FROM gbatemp_attachments ORDER BY rowid').fetchall()

    def test_baseline_new_attachment_no_images_no_external_links(self):
        self.queue(attachment())
        self.queue(attachment(), attachment(2), attachment(3, 'photo.jpg'),
                   {'url': 'https://other.example/file.zip', 'metadata': []})
        self.assertEqual(self.states(), [('baseline', ''), ('pending', '')])
        self.queue(attachment(), attachment(2))
        self.assertEqual(len(self.states()), 2)
        self.cfg['gbatemp']['attachment_backfill'] = True
        self.queue(attachment(), attachment(2))
        self.assertEqual(self.states(), [('pending', ''), ('pending', '')])

    def test_retry_uses_same_drive_id_and_deduplicates_content(self):
        self.cfg['gbatemp']['attachment_backfill'] = True
        self.queue(attachment(1), attachment(2))
        with patch.object(pa, 'download_gbatemp_attachment', return_value=('release.zip', 3, 'sha', 'md5')), \
             patch.object(pa, 'attachment_drive_folder', return_value='folder'), \
             patch.object(pa, 'attachment_drive_id', return_value='allocated') as allocate, \
             patch.object(pa, 'upload_gbatemp_attachment', side_effect=RuntimeError('offline')) as upload:
            pa.process_gbatemp_attachments(self.db, self.cfg)
            self.assertEqual(self.states()[0], ('pending', 'allocated'))
            self.db.execute('UPDATE gbatemp_attachments SET retry_at=0')
            self.db.commit()
            upload.side_effect = None
            pa.process_gbatemp_attachments(self.db, self.cfg)
            pa.process_gbatemp_attachments(self.db, self.cfg)
            self.assertEqual(self.states(), [('done', 'allocated'), ('done', 'allocated')])
            self.assertEqual(allocate.call_count, 1)
            self.assertEqual(upload.call_count, 2)

    def test_poll_queues_and_processes_backfill(self):
        self.cfg['gbatemp']['attachment_backfill'] = True
        self.cfg['gbatemp']['notify'] = False
        doc = thread(attachment())
        doc['posts'][0].update({'text': 'Release', 'links': [], 'author': 'dev',
                                'date': '2026-12-10', 'url': URL + '#post-10'})
        from unittest.mock import Mock
        tracker = Mock()
        with patch.object(pa, 'fetch_gbatemp_thread', return_value=doc), \
             patch.object(pa, 'gdrive_folder', return_value='root'), \
             patch.object(pa, 'gbatemp_sync_drive'), \
             patch.object(pa, 'download_gbatemp_attachment', return_value=('release.zip', 3, 'sha', 'md5')), \
             patch.object(pa, 'attachment_drive_folder', return_value='folder'), \
             patch.object(pa, 'attachment_drive_id', return_value='allocated'), \
             patch.object(pa, 'upload_gbatemp_attachment') as upload:
            self.assertTrue(pa.poll_gbatemp(self.db, self.cfg, tracker))
            self.assertEqual(self.states(), [('done', 'allocated')])
            upload.assert_called_once()
            self.assertTrue(pa.poll_gbatemp(self.db, self.cfg, tracker))
            self.assertEqual(self.states(), [('done', 'allocated')])
            upload.assert_called_once()
        tracker.failed.assert_not_called()

    def test_url_filter(self):
        for url in ('http://gbatemp.net/attachments/x.1/', 'https://gbatemp.net.evil.example/attachments/x.1/',
                    'https://gbatemp.net:444/attachments/x.1/', 'https://user@gbatemp.net/attachments/x.1/',
                    'https://gbatemp.net/threads/x.1/'):
            self.assertFalse(pa.attachment_url_allowed(url))
        self.assertTrue(pa.attachment_url_allowed(attachment()['url']))

    def test_image_and_size_filter(self):
        class Response(io.BytesIO):
            def geturl(self):
                return attachment()['url']
        for mime, data, name, limit in (
                ('image/png', b'not actually png', 'release.zip', 1024),
                ('application/octet-stream', b'\x89PNG\r\n\x1a\nmore', 'release.zip', 1024),
                ('application/zip', b'PK12345', 'release.zip', 2)):
            response = Response(data)
            response.headers = Message()
            response.headers['Content-Type'] = mime
            response.headers['Content-Disposition'] = f'attachment; filename="{name}"'
            response.headers['Content-Length'] = str(len(data))
            self.cfg['gbatemp']['attachment_max_bytes'] = limit
            with patch.object(pa.urllib.request, 'build_opener') as opener:
                opener.return_value.open.return_value = response
                with self.assertRaises(pa.AttachmentSkip):
                    pa.download_gbatemp_attachment(self.cfg, attachment(), io.BytesIO())

    def test_upload_verification_and_chunking(self):
        size = pa.ATTACHMENT_CHUNK + 5
        first = {'Location': 'https://www.googleapis.com/upload/drive/v3/files?upload_id=test'}
        progress = {'Range': f'bytes=0-{pa.ATTACHMENT_CHUNK - 1}'}
        with patch.object(pa, 'attachment_drive_get', side_effect=[
                None, {'size': str(size), 'md5Checksum': 'md5'}]), \
             patch.object(pa, 'attachment_drive_request', side_effect=[
                (200, first, b''), (308, progress, b''), (200, {}, b'{}')]) as request:
            pa.upload_gbatemp_attachment(self.cfg, 'file', 'folder', 'x.zip',
                                         io.BytesIO(b'x' * size), size, 'md5', 'sha')
            self.assertEqual(request.call_count, 3)
            self.assertEqual(len(request.call_args_list[1].args[3]), pa.ATTACHMENT_CHUNK)
            self.assertEqual(len(request.call_args_list[2].args[3]), 5)

    def test_already_created_file_is_not_uploaded_twice(self):
        with patch.object(pa, 'attachment_drive_get', return_value={'size': '3', 'md5Checksum': 'md5'}), \
             patch.object(pa, 'attachment_drive_request') as request:
            pa.upload_gbatemp_attachment(self.cfg, 'file', 'folder', 'x.zip',
                                         io.BytesIO(b'abc'), 3, 'md5', 'sha')
            request.assert_not_called()


if __name__ == '__main__':
    unittest.main()
