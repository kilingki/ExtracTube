import contextlib
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from extractube import cli, store


class WriteExcerptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.video_id = 'example0001'
        self.work = self.data / self.video_id
        self.sentences = self.work / 'audio/alignment_sentences.json'
        store.write(self.sentences, {
            'audio': {'sample_rate': 16000, 'channels': 1, 'num_samples': 160000},
            'time_reference': 'audio_start',
            'overlap_deduplicated': True,
            'sentence_policy_id': 'test',
            'omitted_chunks': [],
            'chunks': [
                {
                    'index': i,
                    'text': text,
                    'language': 'Korean',
                    'items': [{'start_time': i, 'end_time': i + 0.5}],
                }
                for i, text in enumerate(('도입이다.', '물이 끓는다.', '불을 줄인다.'))
            ],
        })
        store.write(self.work / 'metadata.json', {
            'video_id': self.video_id,
            'source_url': f'https://www.youtube.com/watch?v={self.video_id}',
            'results': {
                'sentences': {'kind': 'sentences', 'result_id': 'saved', **store.ref(self.work, self.sentences)},
                'video': {'media': {'audio_to_video_offset_seconds': 2}},
            },
        })

    def run_cli(self):
        return cli.main([
            'write-excerpt', self.video_id, '--data-root', str(self.data),
            '--start', '1', '--end', '3', '--title', '물을 끓이는 절차',
        ])

    def response(self, indices):
        draft = {
            'unit_id': 'excerpt',
            'paragraphs': [{
                'source_indices': indices,
                'claim_mode': 'procedure',
                'key_anchors': [],
                'text': '물이 끓으면 불을 줄인다.',
            }],
            'editorial_candidates': [],
            'unresolved': [],
        }
        return {
            'status': 200,
            'complete': True,
            'body': store.wire({
                'choices': [{
                    'message': {'content': store.wire(draft).decode()},
                    'finish_reason': 'stop',
                }],
            }),
        }

    @patch('extractube.infer.HttpTransport.send')
    def test_one_request_through_cli_and_trace_to_source(self, send):
        send.return_value = self.response([1, 2])
        original = self.sentences.read_bytes()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.run_cli(), 0)
        directory, = (self.work / 'excerpt/runs').iterdir()
        send.assert_called_once()
        endpoint, body, *_ = send.call_args.args
        self.assertTrue(endpoint.endswith('/infer?model=qwen-vlm'))
        self.assertEqual(body, (directory / 'request.json').read_bytes())
        request = store.loads(store.loads(body)['messages'][1]['content'])
        self.assertEqual(request['assigned_sentences'], [
            {'index': 1, 'text': '물이 끓는다.'},
            {'index': 2, 'text': '불을 줄인다.'},
        ])
        snapshot = store.read(directory / 'input.json')
        paragraph, = store.read(directory / 'article.json')['sections'][0]['paragraphs']
        self.assertEqual(paragraph['source_indices'], [1, 2])
        first, second = snapshot['unit']['sentences']
        self.assertEqual((first['video_start'], second['video_end']), ('3.000000000', '4.500000000'))
        html = (directory / 'article.html').read_text()
        self.assertIn('name="viewport"', html)
        self.assertIn(f'data-paragraph="{paragraph["paragraph_id"]}"', html)
        self.assertIn('물이 끓으면 불을 줄인다.', html)
        self.assertEqual(store.read(directory / 'report.json')['quality_status'], 'unreviewed')
        self.assertEqual(self.sentences.read_bytes(), original)

    @patch('extractube.infer.HttpTransport.send')
    def test_invalid_source_indices_preserve_response_without_html(self, send):
        send.return_value = self.response([0, 1, 2])
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.run_cli(), 1)
        directory, = (self.work / 'excerpt/runs').iterdir()
        self.assertEqual((directory / 'response.body').read_bytes(), send.return_value['body'])
        self.assertEqual(store.read(directory / 'report.json')['execution_status'], 'failed')
        self.assertFalse((directory / 'article.html').exists())

    @patch('extractube.infer.HttpTransport.send')
    def test_changed_stage1_input_stops_before_inference(self, send):
        with self.sentences.open('ab') as handle:
            handle.write(b'\n')
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.run_cli(), 1)
        send.assert_not_called()
        self.assertFalse((self.work / 'excerpt').exists())

    def extend_transcript(self):
        saved = store.read(self.sentences)
        template = saved['chunks'][1]
        saved['audio']['num_samples'] = 320000
        saved['chunks'] = [
            {**template, 'index': i, 'items': [{'start_time': i, 'end_time': i + 0.5}]}
            for i in range(20)
        ]
        store.write(self.sentences, saved)
        path = self.work / 'metadata.json'
        metadata = store.read(path)
        record = metadata['results']['sentences']
        record.update(store.ref(self.work, self.sentences))
        store.write(path, metadata)
        return record

    def reply_to_request(self, endpoint, body, *_):
        material = store.loads(store.loads(body)['messages'][1]['content'])
        sentences = material['assigned_sentences']
        # Preserve the model's unit ID and split the first unit to respect its span.
        draft = {
            'unit_id': material['unit_id'],
            'paragraphs': [{
                'source_indices': [row['index'] for row in sentences[k:k + 12]],
                'claim_mode': 'procedure',
                'key_anchors': [],
                'text': '물이 끓는다.',
            } for k in range(0, len(sentences), 12)],
            'editorial_candidates': [],
            'unresolved': [],
        }
        return {'status': 200, 'complete': True, 'body': store.wire({
            'choices': [{'message': {'content': store.wire(draft).decode()}, 'finish_reason': 'stop'}],
        })}

    @patch('extractube.infer.HttpTransport.send')
    def test_full_article_keeps_all_units_in_source_order(self, send):
        self.extend_transcript()
        send.side_effect = self.reply_to_request
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([
                'write-article', self.video_id, '--data-root', str(self.data), '--title', '전체 글',
            ]), 0)
        directory, = (self.work / 'text-article/runs').iterdir()
        built = store.read(directory / 'article.json')
        self.assertEqual(built['title'], '전체 글')
        indices = [
            i for section in built['sections'] for p in section['paragraphs'] for i in p['source_indices']
        ]
        self.assertEqual(indices, list(range(20)))
        self.assertEqual(send.call_count, 2)
        html = (directory / 'article.html').read_text(encoding='utf-8')
        self.assertIn('<details class="reader-tree" open>', html)
        self.assertEqual(html.count('<details class="reader-unit"'), 2)
        self.assertIn('data-open="yes"', html)
        self.assertIn(f'watch?v={self.video_id}&amp;t=2', html)
        self.assertIn('물이 끓는다. <a class="reader-source"', html)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([
                'render-reader', self.video_id, '--data-root', str(self.data),
                '--run', directory.name,
            ]), 0)
        self.assertEqual((directory / 'reader.html').read_bytes(), html.encode())
        self.assertEqual(send.call_count, 2)
        report = store.read(directory / 'report.json')
        self.assertEqual((report['planned_units'], report['completed_units']), (2, 2))
        second = store.read(directory / 'units/block-002/request.json')
        context = store.loads(second['messages'][1]['content'])['previous_context_readonly']
        self.assertEqual([row['index'] for row in context], [16, 17])

    @patch('extractube.cli.run')
    @patch('extractube.infer.HttpTransport.send')
    def test_url_entry_uses_stage1_then_writes_the_article(self, send, run):
        record = self.extend_transcript()
        run.return_value = SimpleNamespace(
            video_id=self.video_id, work_dir=self.work, stages={
                'sentences': SimpleNamespace(reused=True, record=record),
            }, empty_sentences=False, asr_requests=0, fa_requests=0,
            audio_to_video_offset_seconds=None,
        )
        send.side_effect = self.reply_to_request
        url = f'https://www.youtube.com/watch?v={self.video_id}'
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([
                'run', url, '--through', 'article', '--data-root', str(self.data),
            ]), 0)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], url)
        self.assertEqual(run.call_args.kwargs['through'], 'stage1')
        self.assertEqual(send.call_count, 2)
        self.assertEqual(len(list((self.work / 'text-article/runs').glob('*/article.html'))), 1)

    @patch('extractube.infer.HttpTransport.send')
    def test_failure_in_second_unit_keeps_first_draft_without_publishing(self, send):
        self.extend_transcript()
        def answer(endpoint, body, *_):
            if send.call_count == 2:
                return {'status': 503, 'complete': True, 'body': b'unavailable'}
            return self.reply_to_request(endpoint, body)

        send.side_effect = answer
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main([
                'write-article', self.video_id, '--data-root', str(self.data),
            ]), 1)
        directory, = (self.work / 'text-article/runs').iterdir()
        report = store.read(directory / 'report.json')
        self.assertEqual((report['execution_status'], report['completed_units']), ('failed', 1))
        self.assertEqual(report['active_unit'], 'block-002')
        self.assertTrue((directory / 'units/block-001/draft.json').is_file())
        self.assertFalse((directory / 'article.html').exists())

    @patch('extractube.infer.HttpTransport.send')
    def test_full_article_keeps_anchor_warning_separate_from_execution(self, send):
        def answer(endpoint, body, *_):
            response = self.reply_to_request(endpoint, body)
            envelope = store.loads(response['body'])
            message = envelope['choices'][0]['message']
            draft = store.loads(message['content'])
            draft['paragraphs'][0]['key_anchors'] = ['400']
            message['content'] = store.wire(draft).decode()
            response['body'] = store.wire(envelope)
            return response

        send.side_effect = answer
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([
                'write-article', self.video_id, '--data-root', str(self.data),
            ]), 0)
        directory, = (self.work / 'text-article/runs').iterdir()
        report = store.read(directory / 'report.json')
        self.assertEqual(report['execution_status'], 'complete_with_warnings')
        self.assertEqual(report['quality_status'], 'unreviewed')
        self.assertEqual(report['unresolved'], 1)
        section, = store.read(directory / 'article.json')['sections']
        self.assertIn('missing_numeric_anchor:400', section['unresolved'][0]['reason'])

    @patch('extractube.infer.HttpTransport.send')
    def test_library_lists_completed_articles_and_links_to_topic_tree(self, send):
        self.extend_transcript()
        send.side_effect = self.reply_to_request
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([
                'write-article', self.video_id, '--title', '요리 안내', '--data-root', str(self.data),
            ]), 0)
        runs = self.work / 'text-article/runs'
        directory, = runs.iterdir()
        store.write(runs / '20261206T000000Z_000000000000' / 'report.json', {
            'execution_status': 'failed',
        })
        store.write(directory / 'reader-outline.json', {'groups': [
            {'title': '조리 과정', 'sections': [
                {'id': 'block-001', 'title': '물 끓이기'},
                {'id': 'block-002', 'title': '불 조절'},
            ]},
        ]})
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['render-library', '--data-root', str(self.data)]), 0)
        folder = self.data / 'reader-library'
        filename = f'{self.video_id}-{directory.name}.html'
        index = (folder / 'index.html').read_text(encoding='utf-8')
        reader = (folder / filename).read_text(encoding='utf-8')
        self.assertIn(f'href="{filename}"', index)
        self.assertIn('요리 안내', index)
        self.assertIn('조리 과정 물 끓이기 불 조절', index)
        self.assertEqual(index.count('<li data-search='), 1)
        self.assertIn('<details class="reader-group"><summary>조리 과정</summary>', reader)
        self.assertIn('물 끓이기</span></summary>', reader)
        self.assertIn('href="index.html">변환 결과 목록', reader)
        self.assertEqual(reader.count('data-paragraph='), 3)
        self.assertEqual(send.call_count, 2)


    @patch('extractube.infer.HttpTransport.send')
    def test_glossary_keeps_transcript_and_passes_only_terms_seen_in_the_unit(self, send):
        glossary = self.data / 'glossary.json'
        store.write(glossary, {'물이 끓는다': 'Boiling', '없는 표현': 'Absent'})
        saved = self.sentences.read_bytes()
        send.side_effect = self.reply_to_request
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([
                'write-article', self.video_id, '--data-root', str(self.data),
                '--glossary', str(glossary),
            ]), 0)
        directory, = (self.work / 'text-article/runs').iterdir()
        body = store.read(directory / 'units/block-001/request.json')
        material = store.loads(body['messages'][1]['content'])
        self.assertEqual(material['confirmed_terms'], {'물이 끓는다': 'Boiling'})
        self.assertIn('영어 철자와 대소문자', body['messages'][0]['content'])
        self.assertEqual(material['assigned_sentences'][1]['text'], 'Boiling.')
        draft = store.read(directory / 'units/block-001/draft.json')
        self.assertEqual(draft['paragraphs'][0]['text'], 'Boiling.')
        self.assertEqual(self.sentences.read_bytes(), saved)
        self.assertEqual(store.read(directory / 'input.json')['confirmed_terms'], store.read(glossary))

    def test_term_normalization_respects_korean_word_boundaries(self):
        from extractube.excerpt import _normalize_terms

        normalize = _normalize_terms({'키': 'Key', '쿼리': 'Query', 'KV 캐시': 'KV cache'})
        self.assertEqual(
            normalize('시키는 키워드와 키를, 쿼리와 KV 캐시는'),
            '시키는 키워드와 Key를, Query와 KV cache는',
        )
