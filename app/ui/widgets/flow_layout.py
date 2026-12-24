from PyQt6.QtCore import QPoint, QRect, QSize, Qt
from PyQt6.QtWidgets import QLayout


class FlowLayout(QLayout):
    """A row of widgets that continues in the next row when the window is too
    narrow for it, so that no button ends up outside the window."""

    def __init__(self, parent=None, spacing: int = 4):
        super().__init__(parent)
        self._items = []
        self.setSpacing(spacing)
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item):
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int):
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._arrange(QRect(0, 0, width, 0), move=False)

    def setGeometry(self, rect: QRect):
        super().setGeometry(rect)
        self._arrange(rect, move=True)

    @staticmethod
    def _size(item) -> QSize:
        return item.sizeHint().expandedTo(item.minimumSize())

    def sizeHint(self) -> QSize:
        sizes = [self._size(i) for i in self._items]
        return QSize(sum(s.width() for s in sizes) + self.spacing() * max(0, len(sizes) - 1),
                     max((s.height() for s in sizes), default=0))

    def minimumSize(self) -> QSize:
        sizes = [self._size(i) for i in self._items]
        return QSize(max((s.width() for s in sizes), default=0),
                     max((s.height() for s in sizes), default=0))

    def _arrange(self, rect: QRect, move: bool) -> int:
        """Place the widgets row by row; returns the height needed."""
        x, y, row = rect.x(), rect.y(), []
        used = 0

        def finish_row():
            height = max((s.height() for _i, _x, s in row), default=0)
            if move:
                for item, left, size in row:         # centred in their row
                    item.setGeometry(QRect(QPoint(left, y + (height - size.height()) // 2), size))
            return height
        for item in self._items:
            if item.widget() is not None and item.widget().isHidden():
                continue
            size = self._size(item)
            if row and x + size.width() > rect.right() + 1:
                height = finish_row()
                used += height + self.spacing()
                x, y, row = rect.x(), y + height + self.spacing(), []
            row.append((item, x, size))
            x += size.width() + self.spacing()
        return used + finish_row()
