"""Shared navigation controls and archive artwork for the desktop interface."""
from PyQt6.QtCore import QByteArray, QSize, Qt
from PyQt6.QtGui import QIcon, QPainter, QPixmap
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import QLabel, QPushButton


_PATHS = {
    'archive': 'M3 7h18v4H3z M5 11v9h14v-9 M9 15h6 M6 4h12',
    'all': 'M3 4h7v7H3z M14 4h7v7h-7z M3 15h7v5H3z M14 15h7v5h-7z',
    'note': 'M5 3h10l4 4v14H5z M14 3v5h5 M8 12h8 M8 16h6',
    'forward': 'M13 5l7 6-7 6v-4c-5.5 0-8 2.8-10 6 .5-7.5 3.4-10.5 10-11z',
    'comment': 'M5 4h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H9l-5 3v-3a2 2 0 0 1-2-2V7a3 3 0 0 1 3-3z M7 9h10 M7 13h6',
    'other': 'M3 5h7l2 3h9v11H3z',
    'stats': 'M4 3v17h17 M8 15v-4 M13 15V7 M18 15V9',
    'folder': 'M3 6h6l2 3h9v2 M3 6v12l3-7h15l-3 8H3z',
    'download': 'M12 3v12 M7 10l5 5 5-5 M4 16v4h16v-4',
    'account': 'M15.7 8a3.7 3.7 0 1 1-7.4 0 3.7 3.7 0 1 1 7.4 0 M4 20c.4-4 3.6-6.5 8-6.5s7.6 2.5 8 6.5',
    'qr': 'M3 3h6v6H3z M15 3h6v6h-6z M3 15h6v6H3z M15 15h3v3h3v3h-6z',
    'info': 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M12 11v5 M12 7v.2',
}


def artwork(markup, width, height):
    image = QPixmap(width * 2, height * 2)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    QSvgRenderer(QByteArray(markup.encode())).render(painter)
    painter.end()
    image.setDevicePixelRatio(2)
    return image


def glyph(name, size=18, color='#373737'):
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
           f'<path d="{_PATHS[name]}" fill="none" stroke="{color}" stroke-width="1.7" '
           'stroke-linejoin="round" stroke-linecap="round"/></svg>')
    return artwork(svg, size, size)


def label(text, role, parent=None):
    widget = QLabel(text, parent)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setObjectName(role)
    return widget


def button(text, role, callback, icon=None):
    widget = QPushButton(text)
    widget.setObjectName(role)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    if icon:
        widget.setIcon(QIcon(glyph(icon, 16, '#ffffff' if role == 'PrimaryBtn' else '#444444')))
        widget.setIconSize(QSize(16, 16))
    widget.clicked.connect(callback)
    return widget


def brand_mark():
    mark = label('', 'BrandMark')
    mark.setFixedSize(42, 42)
    mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
    mark.setPixmap(glyph('archive', 24, '#ffffff'))
    return mark


def archive_print():
    """A file pocket containing a photograph and a page, drawn at display resolution."""
    svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 230 168">
      <g stroke-linejoin="round" stroke-linecap="round" stroke-width="1.7">
        <path d="M24 64h59l12 9h104v73H24z" fill="#d6d4ce" stroke="#62615d"/>
        <g transform="rotate(-10 77 76)">
          <rect x="34" y="22" width="89" height="102" rx="4" fill="#fff" stroke="#65645f"/>
          <rect x="41" y="30" width="75" height="70" rx="1" fill="#e9e8e2" stroke="#9c9b94"/>
          <circle cx="96" cy="48" r="7" fill="#bdbbb1" stroke="none"/>
          <path d="m42 87 22-22 15 13 10-9 26 24v6H42z" fill="#c8c7bd" stroke="none"/>
        </g>
        <g transform="rotate(8 151 76)">
          <rect x="101" y="37" width="83" height="91" rx="4" fill="#faf9f5" stroke="#65645f"/>
          <path d="M112 53h36m-36 11h57m-57 8h48m-48 8h53" stroke="#b2b0a8"/>
        </g>
        <path d="M23 79h59l12 10h109l-9 56a5 5 0 0 1-5 4H35a5 5 0 0 1-5-4z"
              fill="#e4e2d9" stroke="#55554f"/>
        <rect x="45" y="112" width="44" height="15" rx="3" fill="#faf9f5" stroke="#a6a499"/>
        <path d="M53 120h28" stroke="#89887f"/>
      </g></svg>"""
    return artwork(svg, 230, 168)
