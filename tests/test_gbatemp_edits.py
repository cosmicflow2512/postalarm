import copy
import json
import unittest
from unittest.mock import patch

import postalarm as pa


URL = 'https://gbatemp.net/threads/example.123456/'


def post(pid, text, attachments=None):
    return {'id': str(pid), 'author': 'dev', 'date': '2026-12-10', 'text': text,
            'links': [], 'attachments': attachments or [], 'url': URL + '#post-' + str(pid)}


class GbatempEditTests(unittest.TestCase):
    def setUp(self):
        self.db = pa.database(':memory:')
        self.cfg = {'gbatemp': {'notify': True}, 'rules': {}}
        self.thread = {'url': URL, 'title': 'Example', 'posts': [post(10, 'Original'), post(11, 'Reply')]}

    def tearDown(self):
        self.db.close()

    def observe(self):
        return pa.gbatemp_save_observations(self.db, self.cfg, self.thread)

    def queued(self):
        return self.db.execute('SELECT id, payload FROM pending ORDER BY id').fetchall()

    def test_baseline_new_edit_repeat_and_revert(self):
        self.assertEqual(self.observe()[0], [])
        self.assertEqual(self.queued(), [])
        self.thread['posts'][0]['text'] = 'Release 2'
        self.assertEqual(len(self.observe()[0]), 1)
        self.assertIn('Erster Beitrag bearbeitet', self.queued()[0][1])
        self.assertEqual(self.observe()[0], [])
        self.assertEqual(len(self.queued()), 1)
        self.thread['posts'].append(post(12, 'New reply'))
        self.assertEqual(len(self.observe()[0]), 1)
        self.thread['posts'][0]['text'] = 'Original'
        self.assertEqual(len(self.observe()[0]), 1)
        self.assertEqual(len(self.queued()), 3)
        history = pa.render_gbatemp_history(self.db, self.thread)
        self.assertIn('Original', history)
        self.assertIn('Release 2', history)

    def test_existing_database_migration_and_rules(self):
        self.db.execute('INSERT INTO gbatemp_threads VALUES (?,?,?,?)', (URL, '11', 'existing', 'Example'))
        self.db.commit()
        self.assertEqual(self.observe(), ([], 'existing'))
        self.thread['posts'][0]['text'] = 'New release'
        self.cfg['rules'] = {'thread:' + URL: {'push': False}}
        self.assertEqual(len(self.observe()[0]), 1)
        self.assertEqual(self.queued(), [])
        self.assertIn('Original', pa.render_gbatemp_history(self.db, self.thread))

    def test_attachment_metadata_and_replacement(self):
        self.observe()
        self.thread['posts'][0]['attachments'] = [
            {'url': 'https://gbatemp.net/attachments/a-zip.123/', 'metadata': ['a.zip', '100 KB']}]
        self.assertEqual(len(self.observe()[0]), 1)
        self.assertIn('Anhänge geändert', json.loads(self.queued()[0][1])['title'])
        self.thread['posts'][0]['attachments'][0]['metadata'][1] = '200 KB'
        self.assertEqual(len(self.observe()[0]), 1)
        self.thread['posts'][0]['attachments'][0]['url'] = 'https://gbatemp.net/attachments/a-zip.124/'
        self.assertEqual(len(self.observe()[0]), 1)
        self.assertEqual(self.observe()[0], [])
        self.assertEqual(len(self.queued()), 3)

    def test_parser_attachment_outside_body(self):
        parser = pa.GbatempParser()
        parser.feed('<article class="message--post" id="post-10" data-author="dev">'
                    '<div class="bbWrapper">Release</div><ul class="attachmentList">'
                    '<li><a href="/attachments/a-zip.123/" title="a.zip" data-size="100 KB">a.zip</a></li>'
                    '</ul></article>')
        self.assertEqual(parser.posts[0]['text'], 'Release')
        self.assertEqual(parser.posts[0]['attachments'], [
            {'url': 'https://gbatemp.net/attachments/a-zip.123/', 'metadata': ['100 KB', 'a.zip']}])

    def test_nested_article_followed_by_release_attachments(self):
        def parse(filename, aid):
            parser = pa.GbatempParser()
            parser.feed(
                '<article class="message--post" id="post-10" data-author="dev">'
                '<article class="message-body js-selectToQuote">'
                '<div class="bbWrapper">Release</div></article>'
                '<section class="message-attachments"><h4>Attachments</h4>'
                '<ul class="attachmentList"><li class="file">'
                f'<a href="/attachments/release-zip.{aid}/" title="{filename}">'
                '<span class="file-name">' + filename + '</span></a>'
                '<div class="file-meta">511.9 KB · Views: 42</div>'
                '</li></ul></section></article>'
                '<article class="message--post" id="post-11" data-author="other">'
                '<article class="message-body"><div class="bbWrapper">Reply</div>'
                '</article></article>')
            parser.close()
            return parser.posts

        old = parse('AIO_1.0.1.zip', 123)
        self.assertEqual([p['id'] for p in old], ['10', '11'])
        self.assertEqual(old[0]['text'], 'Release')
        self.assertEqual(old[1]['attachments'], [])
        self.assertEqual(old[0]['attachments'], [
            {'url': 'https://gbatemp.net/attachments/release-zip.123/',
             'metadata': ['AIO_1.0.1.zip']}])
        self.thread['posts'] = old
        for p in old:
            p['url'] = URL + '#post-' + p['id']
        self.cfg['gbatemp']['attachment_backfill'] = True
        self.observe()
        pa.gbatemp_queue_attachments(self.db, self.cfg, self.thread)
        new = parse('AIO_1.0.2.zip', 124)
        for p in new:
            p['url'] = URL + '#post-' + p['id']
        self.thread['posts'] = new
        self.assertEqual(len(self.observe()[0]), 1)
        pa.gbatemp_queue_attachments(self.db, self.cfg, self.thread)
        self.assertEqual(self.db.execute(
            "SELECT post_id, status FROM gbatemp_attachments ORDER BY rowid"
        ).fetchall(), [('10', 'pending'), ('10', 'pending')])
        self.assertIn('AIO_1.0.1.zip', pa.render_gbatemp_history(self.db, self.thread))
        self.assertIn('AIO_1.0.2.zip', pa.render_gbatemp_history(self.db, self.thread))

    def test_drive_retry_and_history(self):
        _, file_id = self.observe()
        with patch.object(pa, 'gdrive_upload', side_effect=RuntimeError('offline')):
            with self.assertRaises(RuntimeError):
                pa.gbatemp_sync_drive(self.db, self.cfg, self.thread, file_id)
        with patch.object(pa, 'gdrive_upload', return_value='main-id') as upload:
            pa.gbatemp_sync_drive(self.db, self.cfg, self.thread, self.observe()[1])
            self.assertEqual(upload.call_count, 1)
            pa.gbatemp_sync_drive(self.db, self.cfg, self.thread, self.observe()[1])
            self.assertEqual(upload.call_count, 1)
        self.thread['posts'][0]['text'] = 'New'
        _, file_id = self.observe()
        with patch.object(pa, 'gdrive_upload', side_effect=['main-id', RuntimeError('history offline')]):
            with self.assertRaises(RuntimeError):
                pa.gbatemp_sync_drive(self.db, self.cfg, self.thread, file_id)
        with patch.object(pa, 'gdrive_upload', return_value='history-id') as upload:
            self.assertEqual(self.observe()[0], [])
            pa.gbatemp_sync_drive(self.db, self.cfg, self.thread, file_id)
            self.assertEqual(upload.call_count, 1)
            self.assertTrue(upload.call_args.args[1].endswith('-history.txt'))
        self.assertEqual(len(self.queued()), 1)

    def test_digest_link_order(self):
        a = post(10, 'Same')
        a['links'] = ['https://a.example', 'https://b.example']
        b = copy.deepcopy(a)
        b['links'].reverse()
        self.assertEqual(pa.gbatemp_post_digest(a), pa.gbatemp_post_digest(b))


if __name__ == '__main__':
    unittest.main()
