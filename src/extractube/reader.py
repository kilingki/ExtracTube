"""Standalone expandable reader for text-first articles."""

from html import escape
from urllib.parse import parse_qsl, urlencode, urlsplit

from . import article, store
from .errors import ContentError
from .media import validate_video_id
from .timestamps import decimal


STYLE = """
.reader-actions{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:16px 0}
.reader-actions[hidden]{display:none}
.reader-actions button{padding:4px 12px;min-height:44px;color:#243c35;background:#f0f4ef;border:1px solid #aabbb1;border-radius:6px}
.reader-tree>summary,.reader-group>summary,.reader-unit>summary{cursor:pointer;padding:9px 10px;line-height:1.45;min-height:44px}
.reader-tree>summary,.reader-group>summary{font-weight:700;border-bottom:1px solid #ccd1ce}
.reader-children{padding-left:10px;border-left:1px solid #ccd1ce}
.reader-unit{margin:6px 0;border-bottom:1px solid #e0e3df}
.reader-unit>summary{color:#20392e}
.reader-unit>summary:focus-visible,.reader-group>summary:focus-visible,.reader-tree>summary:focus-visible{outline:2px solid #226454;outline-offset:-2px}
.reader-time{font-weight:700;font-size:.84em;font-variant-numeric:tabular-nums;margin-right:.6em;white-space:nowrap}
.reader-preview{font-size:.92em;color:#3b5047}
.reader-body{padding:0 12px 10px}
.reader-body p{margin:1em 0}
.reader-source{display:inline-block;font-size:.78em;margin-left:.6em;white-space:nowrap}
.reader-tree,.reader-unit{scroll-margin-top:1rem}
@media(max-width:400px){.reader-body{padding-right:4px}}
"""

SCRIPT = """
const tree = document.querySelector('.reader-tree');
const units = [...tree.querySelectorAll('.reader-group, .reader-unit')];
const actions = document.querySelector('.reader-actions');
actions.addEventListener('click', event => {
    const mode = event.target.dataset.open;
    if (mode === undefined) return;
    if (tree instanceof HTMLDetailsElement) tree.open = true;
    for (const unit of units) unit.open = mode === 'yes';
});
actions.hidden = false;
"""


def _time_label(value):
    minutes, seconds = divmod(max(0, int(decimal(value))), 60)
    return f'{minutes:02d}:{seconds:02d}'


def _source_at(url, value):
    parsed = urlsplit(url)
    parameters = [(key, v) for key, v in parse_qsl(parsed.query, keep_blank_values=True)
                  if key not in ('t', 'start')]
    parameters.append(('t', str(max(0, int(decimal(value))))))
    return parsed._replace(query=urlencode(parameters)).geturl()


def render_tree(built, snapshot, *, outline=None, library_url=None):
    """Render existing paragraphs and saved timestamps without contacting a model."""
    if (
        built['video_id'] != snapshot['video_id']
        or built['source_url'] != snapshot['source_url']
        or len(built['sections']) != len(snapshot['units'])
    ):
        raise ContentError('글과 집필 입력이 일치하지 않습니다.', kind='input')
    groups = reader_groups(built, outline)
    title = escape(built['title'])
    url = built['source_url']
    usable_url = urlsplit(url).scheme in ('http', 'https')
    parts = [
        '<!doctype html><html lang="ko"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        '<link rel="icon" href="data:,">',
        f'<title>{title}</title><style>{article.STYLE}{STYLE}</style></head><body><main>',
        f'<h1>{title}</h1>',
    ]
    if library_url:
        parts.append(f'<a href="{escape(library_url)}">변환 결과 목록</a> · ')
    if usable_url:
        parts.append(f'<a href="{escape(url)}">원본 영상</a>')
    parts.extend([
        '<div class="reader-actions" hidden>',
        '<button type="button" data-open="yes">모두 펼치기</button>',
        '<button type="button" data-open="no">모두 접기</button></div>',
    ])
    if outline is None:
        parts.append('<details class="reader-tree" open><summary>본문</summary><div class="reader-children">')
    else:
        parts.append('<div class="reader-tree">')
    sections = {
        section['unit_id']: (section, unit)
        for section, unit in zip(built['sections'], snapshot['units'])
    }
    for group in groups:
        if group['title']:
            parts.append(
                f'<details class="reader-group"><summary>{escape(group["title"])}</summary>'
                '<div class="reader-children">'
            )
        for entry in group['sections']:
            section, unit = sections[entry['id']]
            if section['unit_id'] != unit['unit_id']:
                raise ContentError('글과 집필 구간의 순서가 일치하지 않습니다.', kind='input')
            times = {row['sentence_index']: row for row in unit['sentences']}
            start = unit['sentences'][0]['video_start']
            end = unit['sentences'][-1]['video_end']
            preview = entry['title']
            parts.extend([
                f'<details class="reader-unit" id="{escape(section["unit_id"])}"><summary>',
                f'<span class="reader-time">{_time_label(start)}–{_time_label(end)}</span> ',
                f'<span class="reader-preview">{escape(preview)}</span></summary><div class="reader-body">',
            ])
            for paragraph in section['paragraphs']:
                pid = escape(paragraph['paragraph_id'])
                text = escape(paragraph['text'])
                when = times[paragraph['source_indices'][0]]['video_start']
                link = ''
                if usable_url:
                    link = (
                        f' <a class="reader-source" href="{escape(_source_at(url, when))}" '
                        f'aria-label="원본 영상 {_time_label(when)}부터 보기">원본 {_time_label(when)}</a>'
                    )
                parts.append(f'<p data-paragraph="{pid}">{text}{link}</p>')
            parts.append('</div></details>')
        if group['title']:
            parts.append('</div></details>')
    parts.append('</div></details>' if outline is None else '</div>')
    parts.append(f'</main><script>{SCRIPT}</script></body></html>')
    return ''.join(parts).encode('utf-8')


def reader_groups(built, outline):
    sections = built['sections']
    if outline is None:
        return [{'title': None, 'sections': [
            {'id': row['unit_id'], 'title': row['title'] if row['title'] != '본문' else ''}
            for row in sections
        ]}]

    groups = outline['groups']
    if (
        not groups
        or any(not group['title'].strip() or not group['sections'] for group in groups)
        or any(not row['title'].strip() for group in groups for row in group['sections'])
        or [row['id'] for group in groups for row in group['sections']]
        != [row['unit_id'] for row in sections]
    ):
        raise ContentError('목차의 모든 구간이 글의 원래 순서대로 한 번씩 있어야 합니다.', kind='input')
    return groups


def saved_reader_inputs(directory):
    outline_path = directory / 'reader-outline.json'
    return (
        store.read(directory / 'article.json'),
        store.read(directory / 'input.json'),
        store.read(outline_path) if outline_path.is_file() else None,
    )


def render_saved_reader(video_id, run_id, *, data_root):
    if not store.RUN.fullmatch(run_id):
        raise ContentError('실행 ID 형식이 유효하지 않습니다.', kind='usage')
    work = store.safe(data_root, validate_video_id(video_id))
    directory = store.safe(work, f'text-article/runs/{run_id}')
    built, snapshot, outline = saved_reader_inputs(directory)
    page = render_tree(built, snapshot, outline=outline)
    output = directory / 'reader.html'
    store.write(output, page, raw=True)
    return output


LIBRARY_STYLE = """
main{max-width:740px}
.library-search{display:block;font:inherit;width:100%;min-height:48px;border:1px solid #aabbb1;border-radius:8px;padding:7px 12px;background:#fff;color:inherit}
.library-results{list-style:none;margin:0;padding:0}
.library-results li{border-bottom:1px solid #ccd1ce}
.library-results a{display:block;padding:14px 0;color:#204d40;font-weight:650;text-underline-offset:.16em}
.library-results small{display:block;color:#56615a;font-weight:400;margin-top:4px}
"""

LIBRARY_SCRIPT = """
const query = document.querySelector('#library-query');
const rows = [...document.querySelectorAll('.library-results li')];
const status = document.querySelector('#library-status');
function filterResults() {
    const terms = query.value.normalize('NFKC').toLocaleLowerCase().trim().split(/\s+/).filter(Boolean);
    let visible = 0;
    for (const result of rows) {
        const text = result.dataset.search.normalize('NFKC').toLocaleLowerCase();
        result.hidden = !terms.every(term => text.includes(term));
        if (!result.hidden) visible++;
    }
    status.textContent = visible ? `${visible}개 결과` : '검색어와 맞는 변환 결과가 없습니다.';
}
query.addEventListener('input', filterResults);
filterResults();
"""


def render_library(*, data_root):
    output = store.safe(data_root, 'reader-library')
    entries = []
    reports = sorted(
        data_root.glob('*/text-article/runs/*/report.json'),
        key=lambda path: path.parent.name,
        reverse=True,
    )
    for path in reports:
        directory = path.parent
        run_id = directory.name
        if not store.RUN.fullmatch(run_id):
            continue
        directory = store.safe(data_root, directory.relative_to(data_root).as_posix())
        report = store.read(directory / 'report.json')
        if report['execution_status'] not in ('complete', 'complete_with_warnings'):
            continue
        built, snapshot, outline = saved_reader_inputs(directory)
        video_id = validate_video_id(built['video_id'])
        if video_id != directory.parents[2].name:
            raise ContentError('변환 결과의 영상 ID와 작업 폴더가 일치하지 않습니다.', kind='input')
        filename = f'{video_id}-{run_id}.html'
        html = render_tree(built, snapshot, outline=outline, library_url='index.html')
        store.write(output / filename, html, raw=True)
        unit = snapshot['units'][-1]
        duration = _time_label(unit['sentences'][-1]['video_end'])
        labels = [
            title
            for group in reader_groups(built, outline)
            for title in [group['title'], *(row['title'] for row in group['sections'])]
            if title
        ]
        search = escape(' '.join((built['title'], video_id, *labels)))
        entries.append(
            f'<li data-search="{search}"><a href="{escape(filename)}">'
            f'{escape(built["title"])}<small>{duration} · {len(snapshot["units"])}개 구간</small></a></li>'
        )

    body = [
        '<!doctype html><html lang="ko"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        '<link rel="icon" href="data:,">',
        f'<title>ExtracTube</title><style>{article.STYLE}{LIBRARY_STYLE}</style></head><body><main>',
        '<h1>ExtracTube</h1><h2>변환 결과</h2>',
        '<label for="library-query">변환 결과 검색</label>',
        '<input id="library-query" class="library-search" type="search" placeholder="글 제목이나 주제로 검색">',
        '<p id="library-status" role="status"></p><ul class="library-results">',
        *entries,
        f'</ul></main><script>{LIBRARY_SCRIPT}</script></body></html>',
    ]
    index = output / 'index.html'
    store.write(index, ''.join(body).encode('utf-8'), raw=True)
    return index
