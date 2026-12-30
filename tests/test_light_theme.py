"""Проверки палитры общих страниц и приходящих отдельно HTMX-фрагментов."""
from pathlib import Path
import re

WEB = Path(__file__).resolve().parents[1] / 'app' / 'web'
DESIGN = (WEB / 'static/css/design.css').read_text(encoding='utf-8')


def luminance(hex_color):
    channels = (v / 255 for v in bytes.fromhex(hex_color))
    linear = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in channels]
    return sum(v * weight for v, weight in zip(linear, (0.2126, 0.7152, 0.0722)))


def test_normal_text_meets_aa_on_light_surfaces():
    colors = dict(re.findall(r'--([\w-]+):\s*#([\da-f]{6});', DESIGN))
    for surface in ('bg', 'surface', 'surface-2', 'selection', 'work-soft',
                    'personal-soft', 'error-soft', 'success-soft'):
        for text in ('ink', 'ink-2', 'ink-3', 'accent-ink', 'success',
                     'warning', 'error', 'work', 'personal'):
            ratio = (luminance(colors[surface]) + 0.05) / (luminance(colors[text]) + 0.05)
            assert ratio >= 4.5, (text, surface, ratio)


def test_templates_and_widgets_use_light_tokens():
    for entry in ('base.html', 'login.html'):
        assert '/web/static/css/design.css' in (WEB / 'templates' / entry).read_text(encoding='utf-8')
    for page in (WEB / 'templates').rglob('*.html'):
        # «Спина и шея» — тёмная карточка-видеотека, намеренно вне светлой палитры.
        if page.name == 'exercises.html':
            continue
        source = page.read_text(encoding='utf-8')
        assert not re.search(r'\b(?:bg|border|text|divide)-(?:dark|stone|gray)-\d', source), page
        assert not re.search(r'(?:background|color|border)[^;{}\n]*:\s*#[\da-f]{6}\b', source), page
        assert not re.search(r'(?:font-size:\s*|text-\[)(?:\d|1[01])(?:\.\d+)?px', source), page
