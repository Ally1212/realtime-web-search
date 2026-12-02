"""Insert approved research tools into the existing Google Analysis view."""
from pathlib import Path

ASSETS = Path(__file__).with_name('assets')


def extend(page):
    marker = '<div id="googleAnalysis">'
    if page.count(marker) != 1 or page.count('</body>') != 1:
        raise ValueError('Google Analysis insertion points changed')
    style = (ASSETS / 'analysis-modules.css').read_text()
    markup = (ASSETS / 'analysis-modules.html').read_text()
    examples = (ASSETS / 'analysis-module-examples.js').read_text()
    script = (ASSETS / 'analysis-modules.js').read_text()
    return (page.replace(marker, markup + marker, 1)
            .replace('</head>', '<style id="analysisModuleStyles">' + style + '</style></head>', 1)
            .replace('</body>', '<script id="analysisModuleScript">' + examples + script + '</script></body>', 1))
