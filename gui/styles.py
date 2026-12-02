"""Monochrome desktop theme shared by the archive and sign-in windows."""

C_BORDER = '#dfdfdc'
C_TEXT_SUB = '#676763'
C_LINK = '#363631'


def build_all_qss():
    return """
    QWidget { font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
              font-size: 13px; color: #272725; }
    QMainWindow, QDialog, QWidget#Workspace, QScrollArea, QStackedWidget { background: #ffffff; }
    QLabel { background: transparent; }
    QScrollArea { border: 0; }
    QScrollArea > QWidget > QWidget { background: #ffffff; }
    QScrollBar:vertical { background: transparent; width: 7px; }
    QScrollBar::handle:vertical { background: #cecec9; min-height: 32px; border-radius: 3px; }
    QScrollBar::handle:vertical:hover { background: #979792; }
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }

    QFrame#Sidebar, QFrame#Cover { background: #f2f2ef; border-radius: 15px; }
    QLabel#BrandMark { background: #2b2c29; border-radius: 12px; }
    QLabel#BrandName { font-size: 19px; font-weight: 700; }
    QLabel#PageTitle { font-size: 24px; font-weight: 700; }
    QLabel#BodyHint, QLabel#CoverCaption { color: #62625c; font-size: 13px; }
    QLabel#CoverCaption { padding-left: 4px; }
    QLabel#Footnote, QLabel#NavCount, QLabel#MomTime { color: #686863; font-size: 11px; }
    QLabel#NavLabel, QLabel#PreviewText { font-size: 13px; }
    QLabel#AccountName, QLabel#MomName { font-weight: 600; font-size: 14px; }
    QLabel#AccountAvatar { background: #dfdfd8; border-radius: 16px; }
    QFrame#Divider { background: #dadad5; }
    QFrame#Toolbar { border-bottom: 1px solid #deded9; }
    QFrame#StatusBar { border-top: 1px solid #e8e8e4; }

    QPushButton { background: white; border: 1px solid #d8d8d4; border-radius: 8px;
                  padding: 7px 12px; color: #292927; }
    QPushButton:hover { background: #f2f2ef; border-color: #ababa5; }
    QPushButton:pressed { background: #e7e7e3; }
    QPushButton:focus { border: 1px solid #64645e; }
    QPushButton#PrimaryBtn { background: #282926; color: white; border-color: #282926; font-weight: 600; }
    QPushButton#PrimaryBtn:hover { background: #42433e; }
    QPushButton#PrimaryBtn:pressed { background: #121310; }
    QPushButton#PrimaryBtn:focus { border: 2px solid #898982; padding: 6px 11px; }
    QPushButton#PrimaryBtn:disabled { background: #777871; border-color: #777871; }
    QPushButton#UserBtn { text-align: left; }
    QPushButton#FlatBtn, QPushButton#MoreBtn { border: 1px solid transparent;
        background: transparent; color: #565650; font-size: 12px; padding: 4px 8px; }
    QPushButton#FlatBtn:hover, QPushButton#MoreBtn:hover { background: #e8e8e4; color: #21211e; }
    QPushButton#NavItem { background: transparent; border: 1px solid transparent; border-radius: 8px; padding: 0; }
    QPushButton#NavItem:hover { background: #e8e8e4; }
    QPushButton#NavItem:checked { background: #ffffff; border-color: #d6d6d0; }
    QPushButton#NavItem:focus, QPushButton#FlatBtn:focus, QPushButton#MoreBtn:focus { border-color: #83837c; }
    QFrame#QrBox, QFrame#ReportSection { background: #ffffff; border: 1px solid #deded9; border-radius: 12px; }
    QFrame#Summary, QFrame#EmptyState { background: #f7f7f4; border-radius: 12px; }
    QLabel#Metric { font-family: "Segoe UI", "Microsoft YaHei UI"; font-size: 21px; font-weight: 600; }
    QLabel#SectionTitle { font-size: 16px; font-weight: 600; }
    QFrame#MomentCard { background: white; border-bottom: 1px solid #e3e3df; }
    QFrame#CommentBox { background: #f3f3f0; border-radius: 9px; }
    QLabel#MomentBody { font-size: 14px; }
    QProgressBar { background: #edede9; color: #363633; border: 0; border-radius: 4px; text-align: center; }
    QProgressBar::chunk { background: #8c8d83; border-radius: 3px; }
    QProgressBar#Distribution::chunk { background: #64655e; border-radius: 2px; }
    QToolTip { background: #282925; color: white; border: 0; padding: 4px; }
    """
