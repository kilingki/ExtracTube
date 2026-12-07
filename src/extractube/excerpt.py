"""Write a text-first article from a saved Stage 1 result."""

from datetime import datetime, timezone
from hashlib import sha256
import re
from time import monotonic
from urllib.parse import urlencode
from uuid import uuid4

from . import article, content_plan, infer, prompts, reader, store, writing
from .errors import ContentError
from .media import validate_video_id
from .timestamps import decimal, seconds
from .visual_input import flatten


def write_excerpt(video_id, start, end, title, settings, *, data_root):
    """Write sentence positions [start, end) with one inference call."""
    return _write(video_id, title, settings, data_root, span=(start, end))


TERM_GUIDANCE = (
    '\nconfirmed_terms는 원본에서 확인한 표기의 대응표다. '
    '서술과 조사는 한국어로 쓰고, 해당 전문용어를 본문과 key_anchors에 쓸 때는 '
    '제공된 영어 철자와 대소문자를 유지한다. 발화에 해당하는 용어만 적용한다. '
    '영어 약어는 그대로 보존하고 추정으로 풀어 쓰지 않는다.'
)


_TERM_SUFFIXES = (
    '으로는', '에서는', '으로도', '이랑', '이라고', '이라는', '부터', '까지',
    '급으로', '별로', '처럼', '에게', '에서', '으로', '이며', '이다', '이고',
    '와', '과', '랑', '은', '는', '이', '가', '을', '를', '의', '도', '만', '에', '로', '급', '들', '별',
)


def _normalize_terms(glossary):
    if not glossary:
        return lambda text: text
    terms = {key.casefold(): value for key, value in glossary.items()}
    aliases = '|'.join(re.escape(key) for key in sorted(terms, key=len, reverse=True))
    suffixes = '|'.join(_TERM_SUFFIXES)
    # Accept Korean particles, without matching keys inside unrelated words.
    expression = re.compile(rf'(?<!\w)(?:{aliases})(?=(?:{suffixes})?(?!\w))', re.IGNORECASE)
    return lambda text: expression.sub(lambda match: terms.get(match[0].casefold(), match[0]), text)


def write_article(video_id, title, settings, *, data_root, expected_sentences=None, glossary=None):
    """Write all saved sentences in order, then publish one HTML file."""
    if glossary is not None and (
        not isinstance(glossary, dict)
        or not glossary
        or any(
            not isinstance(key, str) or not key.strip()
            or not isinstance(value, str) or not value.strip()
            for key, value in glossary.items()
        )
    ):
        raise ContentError('용어 JSON은 전사 표기와 확인된 표기의 대응 객체여야 합니다.', kind='usage')
    return _write(
        video_id, title, settings, data_root, expected_sentences=expected_sentences, glossary=glossary
    )


def _write(video_id, title, settings, data_root, *, span=None, expected_sentences=None, glossary=None):
    import jsonschema

    work = store.safe(data_root, validate_video_id(video_id))
    metadata = store.read(store.safe(work, 'metadata.json'))
    if metadata['video_id'] != video_id or not metadata['source_url']:
        raise ContentError('Stage 1 영상 정보가 일치하지 않습니다.', kind='input')

    records = metadata['results']
    source = records['sentences']
    if expected_sentences is not None and store.identity(source) != store.identity(expected_sentences):
        raise ContentError('Stage 1 반환 후 문장 기록이 변경되었습니다.', kind='input')
    raw = store.safe(work, source['path']).read_bytes()
    if sha256(raw).hexdigest() != source['sha256']:
        raise ContentError('Stage 1 문장 파일이 저장 기록과 일치하지 않습니다.', kind='input')
    payload = store.loads(raw)
    sentences, warnings = flatten(payload)
    if not sentences:
        raise ContentError('집필할 전사 문장이 없습니다.', kind='input')
    start, end = span if span is not None else (0, len(sentences))
    if not 0 <= start < end <= len(sentences) or (span is not None and end - start > 18):
        raise ContentError(
            f'0부터 {len(sentences)} 사이에서 연속된 문장 1~18개를 선택해야 합니다.',
            kind='usage',
        )
    title = title.strip() if title is not None else f'영상 {video_id}'
    if not title or len(title) > 60:
        raise ContentError('제목은 공백을 제외하고 1~60자여야 합니다.', kind='usage')
    selected = sentences[start:end]

    offset = decimal(records['video']['media']['audio_to_video_offset_seconds'])
    selected = [
        {
            'sentence_index': row['sentence_index'],
            'source_chunk_index': row['source_chunk_index'],
            'text': row['text'],
            'audio_start': row['audio_start'],
            'audio_end': row['audio_end'],
            'video_start': seconds(decimal(row['audio_start']) + offset),
            'video_end': seconds(decimal(row['audio_end']) + offset),
        }
        for row in selected
    ]
    units = _make_units(selected, title, span is not None)
    if len(units) > settings.max_inference_calls:
        raise ContentError(
            f'집필에 {len(units)}회가 필요합니다. 호출 상한은 {settings.max_inference_calls}회입니다.',
            kind='usage',
        )

    url = metadata['source_url']
    run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ_') + uuid4().hex[:12]
    namespace = 'excerpt' if span is not None else 'text-article'
    directory = store.safe(work, f'{namespace}/runs/{run_id}')
    directory.mkdir(parents=True, exist_ok=False)
    snapshot = {
        'video_id': video_id,
        'source_url': url,
        'stage1_sentences': {key: source[key] for key in ('result_id', 'path', 'sha256')},
        'sentence_policy_id': payload['sentence_policy_id'],
        'sentence_range': [start, end],
        'audio_to_video_offset_seconds': seconds(offset),
        'stage1_warnings': warnings,
    }
    snapshot.update({'unit': units[0]} if span is not None else {'units': units})
    if glossary:
        snapshot['confirmed_terms'] = glossary
    store.write(directory / 'input.json', snapshot)
    endpoint = (
        settings.infer_base_url.rstrip('/') + '/infer?' + urlencode({'model': settings.qwen_model_id})
    )
    report = {
        'execution_status': 'running',
        'quality_status': 'unreviewed',
        'endpoint': endpoint,
        'timeout_seconds': settings.timeout_seconds,
        'inference_calls': 0,
        'planned_units': len(units),
        'completed_units': 0,
        'http_seconds': 0,
    }
    store.write(directory / 'report.json', report)

    drafts = []
    normalize = _normalize_terms(glossary)
    try:
        for unit in units:
            job_dir = directory if span is not None else directory / 'units' / unit['unit_id']
            spec = {'task': 'content.write', 'unit': unit, 'schema': writing.schema(unit)}
            if span is None:
                spec.update(soft_anchor_fallback=True, soft_anchor_reason='집필 결과 확인 필요')
            material = writing.payload(unit, url)
            prompt = prompts.CONTENT_WRITE
            if glossary:
                transcript = ' '.join(
                    sentence['text'] for sentence in unit['previous_context'] + unit['sentences']
                ).casefold()
                terms = {key: value for key, value in glossary.items() if key.casefold() in transcript}
                if terms:
                    material['confirmed_terms'] = terms
                    for field in ('assigned_sentences', 'previous_context_readonly'):
                        for sentence in material[field]:
                            sentence['text'] = normalize(sentence['text'])
                    prompt += TERM_GUIDANCE
            body = store.wire(
                content_plan.request_body(settings, prompt, material, spec['schema'], 'content_write')
            )
            if len(body) > settings.max_request_bytes:
                raise ValueError('집필 요청이 본문 크기 상한을 초과합니다.')
            timeout = min(settings.timeout_seconds, settings.max_http_seconds - report['http_seconds'])
            if timeout <= 0:
                raise ValueError('집필 HTTP 시간 상한에 도달했습니다.')
            store.write(job_dir / 'request.json', body, raw=True)
            report.update(active_unit=unit['unit_id'], inference_calls=report['inference_calls'] + 1)
            store.write(directory / 'report.json', report)
            started = monotonic()
            try:
                response = infer.make_transport(settings).send(
                    endpoint, body, timeout, settings.max_response_bytes, lambda status, headers: None,
                )
            finally:
                report['http_seconds'] += round(monotonic() - started, 6)
            store.write(job_dir / 'response.body', response['body'], raw=True)
            call = {'http_status': response['status'], 'response_complete': response['complete']}
            store.write(job_dir / 'response.json', call)
            if span is not None:
                report.update(call)
            if not response['complete']:
                raise ValueError(response['error'])
            draft, _, _ = infer.parse_response(
                response['body'], response['status'], spec, False, validator=writing.validate
            )
            if glossary:
                for paragraph in draft['paragraphs']:
                    paragraph['text'] = normalize(paragraph['text'])
                    paragraph['key_anchors'] = [normalize(anchor) for anchor in paragraph['key_anchors']]
            store.write(job_dir / 'draft.json', draft)
            drafts.append(draft)
            report['completed_units'] = len(drafts)
            store.write(directory / 'report.json', report)

        bundle = {
            'video_id': video_id,
            'source_url': url,
            'assets': [],
            'coverage': {'sentence_range': [start, end]},
            'omitted_audio_chunks': payload['omitted_chunks'] if span is None else [],
            'source': {'audio_to_video_offset_seconds': seconds(offset)},
            'sentences': selected,
            'units': units,
        }
        plan = {'units': units}
        built = article.assemble(bundle, None, plan, drafts, title)
        article.validate(built, bundle, plan)
        html = reader.render_tree(built, snapshot) if span is None else article.render(built, work)
        store.write(directory / 'article.json', built)
        store.write(directory / 'article.html', html, raw=True)
    except (ValueError, jsonschema.ValidationError) as exc:
        report.update(execution_status='failed', error=str(exc)[:400])
        store.write(directory / 'report.json', report)
        raise ContentError('집필 결과 검증 실패: ' + report['error'], diagnostic=directory) from exc
    except (OSError, KeyboardInterrupt) as exc:
        report.update(execution_status='unknown', error=type(exc).__name__)
        store.write(directory / 'report.json', report)
        if isinstance(exc, KeyboardInterrupt):
            raise
        raise ContentError('집필 실행을 마치지 못했습니다.', diagnostic=directory) from exc

    report.pop('active_unit', None)
    unresolved = sum(len(d['unresolved']) for d in drafts)
    report.update(
        execution_status='complete_with_warnings' if unresolved else 'complete',
        unresolved=unresolved,
    )
    store.write(directory / 'report.json', report)
    return directory


def _make_units(sentences, title, single):
    units = []
    start = 0
    while start < len(sentences):
        end = start
        size = 0
        while end < len(sentences) and end - start < 18:
            size += len(sentences[end]['text'])
            if size > 4000:
                break
            end += 1
        if end == start or (single and end != len(sentences)):
            raise ContentError('집필 구간의 원문은 총 4,000자 이하여야 합니다.', kind='usage')
        units.append({
            'unit_id': 'excerpt' if single else f'block-{len(units) + 1:03d}',
            'root_index': 0,
            'root_title': title if single else '본문',
            'title': title if single else '본문',
            'sentences': sentences[start:end],
            'previous_context': sentences[max(0, start - 2):start],
            'asset_refs': [],
        })
        start = end
    return units
