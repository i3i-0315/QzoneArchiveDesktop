from PyQt6.QtCore import QThread, pyqtSignal


class BackupWorker(QThread):
    progress = pyqtSignal(str, int)
    ready = pyqtSignal(dict)
    cancelled = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, account, source, destination, parent=None):
        super().__init__(parent)
        self.account = account
        self.source = source
        self.destination = destination

    def run(self):
        from gui.offline_archive import OfflineExportCancelled, export_offline_archive
        try:
            result = export_offline_archive(
                self.account, self.source, self.destination,
                progress=self.progress.emit, cancelled=self.isInterruptionRequested)
            self.ready.emit(result)
        except OfflineExportCancelled:
            self.cancelled.emit()
        except Exception as error:
            self.failed.emit(str(error))
