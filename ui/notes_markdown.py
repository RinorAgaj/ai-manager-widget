"""Safe Markdown preview and source-preserving editor commands."""
from __future__ import annotations

import html
import re
from pathlib import Path
from urllib.parse import unquote

import mistune
from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QImageReader, QTextCursor

# Placeholder for task links. '{' is percent-encoded in every author URL, so no
# link written in a note can collide with it; see _number_tasks.
_TASK_HREF = 'href="task:{T}"'
PREVIEW_LIMIT = 1_500_000  # characters; larger notes open as raw text instead of freezing the UI


def local_path(url: str, base_dir: Path | None) -> Path | None:
    """The local file a link or image URL points to, or None for web/other URLs.

    Accepts relative paths (resolved against the note's folder), file:// URLs
    and Windows drive paths. Query strings and #fragments are ignored.
    """
    value = unquote(url.strip())
    if re.match(r'^[A-Za-z]:[\\/]', value):
        return Path(value.split('#', 1)[0])
    parsed = QUrl(value)
    if parsed.scheme().lower() == 'file':
        return Path(parsed.toLocalFile()) if parsed.toLocalFile() else None
    if parsed.scheme() or not base_dir:
        return None
    relative = value.split('#', 1)[0].split('?', 1)[0]
    return (Path(base_dir) / relative) if relative else None


def slugify(text: str) -> str:
    """GitHub-style heading anchor, so a note's own table of contents links work."""
    plain = html.unescape(re.sub(r'<[^>]+>', '', text)).strip().lower()
    return re.sub(r'\s', '-', re.sub(r'[^\w\- ]', '', plain))


class PreviewRenderer(mistune.HTMLRenderer):
    def __init__(self, base_dir: Path | None = None, image_width: int = 760):
        super().__init__(escape=True)
        self.code_blocks: list[str] = []
        self.tasks = 0
        self.base_dir = Path(base_dir) if base_dir else None
        self.image_width = max(120, image_width)
        self._slugs: dict[str, int] = {}

    def heading(self, text: str, level: int, **attrs) -> str:
        slug = slugify(text) or 'section'
        seen = self._slugs.get(slug, 0)
        self._slugs[slug] = seen + 1
        anchor = slug if not seen else f'{slug}-{seen}'
        return f'<h{level} id="{html.escape(anchor, quote=True)}">{text}</h{level}>\n'

    def block_code(self, code: str, info: str | None = None) -> str:
        # Plain ``` fences, indented code and tab-indented lines have no info
        # string; indexing .split()[0] on them crashed the whole app (4.2.1).
        index = len(self.code_blocks)
        self.code_blocks.append(code)
        language = html.escape(next(iter((info or '').split()), ''))
        return (f'<table class="code" width="100%"><tr><td class="codebar">{language or "code"}</td>'
                f'<td class="codebar" align="right"><a href="copycode:{index}">Copy</a></td></tr>'
                f'<tr><td colspan="2"><pre>{html.escape(code)}</pre></td></tr></table>')

    def task_list_item(self, text: str, checked: bool = False) -> str:
        # Mistune renders a nested item before its parent finishes, so a counter
        # here would number tasks out of source order. The placeholder is
        # numbered afterwards in document order, matching toggle_task.
        self.tasks += 1
        marker = '☑' if checked else '□'
        klass = 'done' if checked else 'todo'
        return f'<li class="{klass}" style="list-style-type:none"><a {_TASK_HREF}>{marker}</a> {text}</li>'

    def image(self, text: str, url: str, title: str | None = None) -> str:
        alt = html.escape(html.unescape(re.sub(r'<[^>]+>', '', text)))
        path = local_path(url, self.base_dir)
        if path is not None:
            try:
                reader = QImageReader(str(path))
                size = reader.size() if path.is_file() and reader.canRead() else None
            except OSError:
                size = None
            if size is not None and size.width() > 0:
                width = min(size.width(), self.image_width)
                source = html.escape(QUrl.fromLocalFile(str(path.resolve())).toString(), quote=True)
                return f'<img src="{source}" alt="{alt}" width="{width}" />'
        # QTextBrowser must not fetch remote image resources just by previewing
        # a local note. The link remains available for an intentional click.
        return f'<a href="{html.escape(url, quote=True)}">[Image: {alt}]</a>'


CSS = """
body { background: #11151f; color: #b8c4d7; font-family: 'Segoe UI'; font-size: 14px; line-height: 1.5; }
h1, h2, h3, h4, h5, h6 { color: #f1f5f9; margin-top: 20px; margin-bottom: 10px; }
h1 { font-size: 23px; } h2 { font-size: 20px; } h3 { font-size: 17px; } h4, h5, h6 { font-size: 15px; }
p { margin: 8px 0 14px 0; } a { color: #83b6ff; text-decoration: none; }
code { color: #ffbf64; background: #1b2434; font-family: Consolas; }
pre { color: #d9e4f3; background: #0e131c; font-family: Consolas; white-space: pre-wrap; margin: 6px; }
blockquote { color: #a9bedb; background: #1a2639; border-left: 3px solid #3b82f6; padding: 10px; }
table { border-collapse: collapse; margin: 12px 0; } th, td { border: 1px solid #2a364a; padding: 6px 10px; }
th { background: #1d293b; color: #dbe8fc; } .code { width: 100%; background: #0e131c; }
.codebar { background: #1a2537; color: #9fb2cb; font-family: Consolas; font-size: 11px; }
li { margin: 3px 0; } .done { color: #7f8d9f; text-decoration: line-through; }
hr { color: #334157; } strong { color: #edf4ff; } del { color: #7f8d9f; }
.footnotes { color: #95a6bf; font-size: 12px; } sup { font-size: 10px; }
"""


def _number_tasks(body: str) -> str:
    parts = body.split(_TASK_HREF)
    return ''.join(part + (f'href="task:{i}"' if i < len(parts) - 1 else '') for i, part in enumerate(parts))


def render_markdown(source: str, base_dir: Path | None = None, image_width: int = 760) -> tuple[str, list[str], int]:
    """HTML for the preview, the raw code blocks (for Copy) and the task count."""
    renderer = PreviewRenderer(base_dir, image_width)
    # Methods defined on PreviewRenderer take precedence over the plugins' own renderers.
    markdown = mistune.create_markdown(renderer=renderer,
                                       plugins=['task_lists', 'table', 'strikethrough', 'url', 'footnotes'])
    body = _number_tasks(markdown(source))
    return f'<html><head><style>{CSS}</style></head><body>{body}</body></html>', renderer.code_blocks, renderer.tasks


def plain_preview(source: str) -> str:
    """Fallback preview: the note's own text, escaped, never interpreted."""
    return f'<html><head><style>{CSS}</style></head><body><pre>{html.escape(source)}</pre></body></html>'


_TASK_LINE = re.compile(r'^(\s*(?:>\s*)*(?:[-+*]|\d+[.)])\s+)\[([ xX])\](?=[ \t]+\S)')
_FENCE = re.compile(r'^\s*(?:>\s*)*(`{3,}|~{3,})')


def toggle_task(source: str, ordinal: int, expected: int | None = None) -> str:
    """Flip the ordinal-th task box in the source text.

    `expected` is the task count the preview rendered. When the source scan
    finds a different number (unusual list syntax), the mapping is ambiguous
    and the source is returned unchanged rather than toggling the wrong line.
    """
    matches = []
    offset = 0
    fence = None
    for line in source.splitlines(keepends=True):
        marker = _FENCE.match(line)
        if marker:
            run = marker.group(1)
            if fence is None:
                fence = (run[0], len(run))
            elif run[0] == fence[0] and len(run) >= fence[1]:
                fence = None
        elif fence is None:
            match = _TASK_LINE.match(line)
            if match:
                matches.append((offset + match.start(2), offset + match.end(2), match.group(2)))
        offset += len(line)
    if ordinal < 0 or ordinal >= len(matches) or (expected is not None and expected != len(matches)):
        return source
    start, end, current = matches[ordinal]
    marker = ' ' if current.lower() == 'x' else 'x'
    return source[:start] + marker + source[end:]


def looks_like_markdown_block(text: str) -> bool:
    if '\n' not in text:
        return False
    return bool(re.search(r'(?m)^\s*(?:#{1,6}\s|[-*+]\s|\d+[.)]\s|>\s|```|\|.+\|\s*$)', text)
                or re.search(r'\*\*[^*\n]+\*\*|\[[^]]+\]\(https?://', text))


_LIST_ITEM = re.compile(r'^(\s*)(?:([-*+])|(\d+)([.)]))(\s+)(\[[ xX]\](?:\s+|$))?')


def continue_list(editor) -> bool:
    """Enter inside a Markdown list item starts the next item (one undo step).

    Enter on an empty item removes its marker instead, ending the list. Returns
    False when the cursor is not in a list item so the key behaves normally.
    """
    cursor = editor.textCursor()
    if cursor.hasSelection():
        return False
    line = cursor.block().text()
    match = _LIST_ITEM.match(line)
    column = cursor.positionInBlock()
    if not match or column < match.end():
        return False
    indent, bullet, number, delimiter, space, task = match.groups()
    cursor.beginEditBlock()
    try:
        if not line[match.end():].strip():
            cursor.movePosition(QTextCursor.MoveOperation.StartOfBlock)
            cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
            cursor.insertText('')
        else:
            marker = bullet or f'{int(number) + 1}{delimiter}'
            cursor.insertText('\n' + indent + marker + (space if len(space) < 5 else ' ') + ('[ ] ' if task else ''))
        editor.setTextCursor(cursor)
    finally:
        cursor.endEditBlock()
    editor.ensureCursorVisible()
    return True


def apply_format(editor, action: str, url: str = '') -> None:
    """One Qt undo unit per formatting command, with normal text as source."""
    cursor = editor.textCursor()
    cursor.beginEditBlock()
    try:
        selected = cursor.selectedText().replace('\u2029', '\n')
        if action in ('bold', 'italic', 'code', 'link'):
            if action == 'link':
                label = selected or 'link text'
                replacement = f'[{label}]({url})'
                offset = len(replacement) if selected else 1
            else:
                mark = {'bold': '**', 'italic': '*', 'code': '`'}[action]
                replacement = mark + selected + mark
                offset = len(mark) + len(selected) if selected else len(mark)
            start = cursor.selectionStart()
            cursor.insertText(replacement)
            cursor.setPosition(start + offset)
        elif action in ('bullet', 'check', 'heading'):
            first = cursor.selectionStart()
            last = cursor.selectionEnd()
            cursor.setPosition(first)
            cursor.movePosition(QTextCursor.MoveOperation.StartOfBlock)
            begin = cursor.position()
            cursor.setPosition(last, QTextCursor.MoveMode.KeepAnchor)
            cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
            lines = cursor.selectedText().replace('\u2029', '\n').split('\n')
            output = []
            for line in lines:
                if action == 'bullet':
                    output.append(re.sub(r'^\s*[-*+]\s+', '', line) if re.match(r'^\s*[-*+]\s+', line) else '- ' + line)
                elif action == 'check':
                    output.append(re.sub(r'^\s*[-*+]\s+\[[ xX]\]\s*', '', line)
                                  if re.match(r'^\s*[-*+]\s+\[[ xX]\]\s*', line) else '- [ ] ' + line)
                else:
                    match = re.match(r'^(#{1,6})\s+(.*)$', line)
                    output.append(('#' * (len(match.group(1)) + 1) + ' ' + match.group(2))
                                  if match and len(match.group(1)) < 3 else
                                  (match.group(2) if match else '# ' + line))
            cursor.insertText('\n'.join(output))
            cursor.setPosition(begin + len('\n'.join(output)))
        editor.setTextCursor(cursor)
    finally:
        cursor.endEditBlock()
