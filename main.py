"""Windows-монитор данных с Arduino Nano (BMP280 + AHT20)."""
import csv
import re
import sys
import time
from collections import deque

import pyqtgraph as pg
import serial
import serial.tools.list_ports
from PySide6.QtCore import QThread, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDoubleSpinBox, QFileDialog, QHBoxLayout, QLabel,
    QMainWindow, QPushButton, QStatusBar, QTabWidget, QVBoxLayout, QWidget,
)

MAX_POINTS = 3600  # 1 час при опросе раз в секунду
NUM = r"-?\d+(?:[.,]\d+)?|nan|NAN|--|null"

FIELD_RE = re.compile(r"(T_BMP|P|ALT|T_AHT|RH)\s*=\s*(" + NUM + r")", re.I)
RU_RE = {
    "T_BMP": re.compile(r"BMP280\s*\|\s*T:\s*(" + NUM + r")"),
    "P": re.compile(r"\|\s*P:\s*(" + NUM + r")"),
    "ALT": re.compile(r"\|\s*H:\s*(" + NUM + r")"),
    "T_AHT": re.compile(r"AHT20\s*\|\s*T:\s*(" + NUM + r")"),
    "RH": re.compile(r"Влажность:\s*(" + NUM + r")"),
}


def to_float(s):
    try:
        return float(s.replace(",", "."))
    except ValueError:
        return float("nan")


def parse_line(line):
    """Возвращает dict с ключами T_BMP, P, ALT, T_AHT, RH или None."""
    if "DATA|" in line:
        found = dict(FIELD_RE.findall(line))
        if found:
            return {k: to_float(v) for k, v in found.items()}
    else:
        found = {}
        for key, rx in RU_RE.items():
            m = rx.search(line)
            if m:
                found[key] = m.group(1)
        if found:
            return {k: to_float(v) for k, v in found.items()}
    return None


class ElapsedAxis(pg.AxisItem):
    """Ось времени: подписи в реальном времени ЧЧ:ММ:СС, координаты — секунды от запуска."""

    def __init__(self, t0, **kwargs):
        super().__init__(**kwargs)
        self.t0 = t0

    def tickStrings(self, values, scale, spacing):
        return [
            time.strftime("%H:%M:%S", time.localtime(self.t0 + v))
            for v in values
        ]


class SerialWorker(QThread):
    data = Signal(dict)
    status = Signal(str)
    raw_line = Signal(str)

    def __init__(self, port, baud=9600, parent=None):
        super().__init__(parent)
        self.port = port
        self.baud = baud
        self.running = True

    def stop(self):
        self.running = False
        self.wait(2000)

    def run(self):
        try:
            with serial.Serial(self.port, self.baud, timeout=0.2) as ser:
                ser.reset_input_buffer()
                self.status.emit(f"Подключено: {self.port} @ {self.baud}")
                while self.running:
                    raw = ser.readline()
                    if not raw:
                        continue
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    self.raw_line.emit(line[:160])
                    parsed = parse_line(line)
                    if parsed:
                        self.data.emit(parsed)
        except Exception as e:
            self.status.emit(f"Ошибка порта: {e}")
        finally:
            self.status.emit("Отключено")


class Tile(QLabel):
    def __init__(self, caption, unit):
        super().__init__("—")
        self.caption = caption
        self.unit = unit
        self.setAlignment(Qt.AlignCenter)
        self.setStyleSheet(
            "border: 1px solid #d0d0d0; border-radius: 8px; "
            "background: #f7f7f7; padding: 10px;"
        )

    def set_value(self, value, digits=2):
        if value is None or value != value:  # NaN
            self.setText(f"{self.caption}\n— {self.unit}")
        else:
            self.setText(f"{self.caption}\n{value:.{digits}f} {self.unit}")


# Владивосток: высота ~40 м над уровнем моря.
# Для пересчёта давления на уровень моря (QNH) используется барометрическая формула.
VLADIVOSTOK_ALTITUDE_M = 40.0


def pressure_to_sea_level(p_hpa, altitude_m, temp_c=15.0):
    """Пересчёт измеренного давления в давление на уровне моря (гПа)."""
    if p_hpa is None or p_hpa != p_hpa or p_hpa <= 0:
        return float("nan")
    temp_k = temp_c + 273.15
    if temp_k <= 0:
        return float("nan")
    return p_hpa * ((1.0 - (0.0065 * altitude_m) / (temp_k + 0.0065 * altitude_m)) ** -5.257)


class Monitor(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("BMP280 + AHT20 Monitor")
        self.resize(1000, 740)

        self.t0 = time.time()
        self.worker = None
        self.packets = 0
        self.last_rx = 0.0
        self.ts = deque(maxlen=MAX_POINTS)  # секунды от запуска
        self.series = {k: deque(maxlen=MAX_POINTS) for k in
                       ("T_BMP", "T_AHT", "RH", "P", "ALT", "P_SEA")}
        self.csv_writer = None
        self.csv_file = None
        self.pending = {}
        self.pending_ts = 0.0
        self.last_commit = 0.0

        # --- панель подключения ---
        self.port_box = QComboBox()
        self.baud_box = QComboBox()
        self.baud_box.addItems(["9600", "115200"])
        self.refresh_btn = QPushButton("Обновить")
        self.refresh_btn.clicked.connect(self.refresh_ports)
        self.connect_btn = QPushButton("Подключить")
        self.connect_btn.clicked.connect(self.toggle_connection)
        self.log_btn = QPushButton("Запись CSV: выкл")
        self.log_btn.setCheckable(True)
        self.log_btn.clicked.connect(self.toggle_log)

        top = QHBoxLayout()
        top.addWidget(QLabel("COM-порт:"))
        top.addWidget(self.port_box, 1)
        top.addWidget(self.refresh_btn)
        top.addWidget(QLabel("Скорость:"))
        top.addWidget(self.baud_box)
        top.addWidget(self.connect_btn)
        top.addWidget(self.log_btn)
        self.refresh_ports()

        # --- коррекция для Владивостока ---
        self.altitude_box = QDoubleSpinBox()
        self.altitude_box.setRange(-100.0, 5000.0)
        self.altitude_box.setDecimals(0)
        self.altitude_box.setSuffix(" м")
        self.altitude_box.setValue(VLADIVOSTOK_ALTITUDE_M)
        self.altitude_box.setToolTip("Высота места над уровнем моря (Владивосток: ~40 м)")

        corr = QHBoxLayout()
        corr.addWidget(QLabel("Город: Владивосток"))
        corr.addSpacing(12)
        corr.addWidget(QLabel("Высота над уровнем моря:"))
        corr.addWidget(self.altitude_box)
        corr.addStretch(1)

        # --- плитки со значениями ---
        self.tiles = {
            "T_BMP": Tile("BMP280 · Температура", "°C"),
            "T_AHT": Tile("AHT20 · Температура", "°C"),
            "RH": Tile("AHT20 · Влажность", "%"),
            "P": Tile("BMP280 · Давление (факт.)", "гПа"),
            "P_SEA": Tile("Давление на ур. моря", "гПа"),
            "ALT": Tile("BMP280 · Высота", "м"),
        }
        tiles_lay = QHBoxLayout()
        for tile in self.tiles.values():
            tile.setMinimumWidth(140)
            tiles_lay.addWidget(tile)

        # --- графики ---
        self.plot_temp = self.make_plot("Температура / Влажность", "°C / %")
        self.curve_tbmp = self.plot_temp.plot([], [], pen=pg.mkPen("#d62728", width=2), name="T BMP280")
        self.curve_taht = self.plot_temp.plot([], [], pen=pg.mkPen("#1f77b4", width=2), name="T AHT20")
        self.curve_rh = self.plot_temp.plot([], [], pen=pg.mkPen("#2ca02c", width=2), name="RH %")
        self.plot_temp.addLegend()

        press_page = QWidget()
        press_lay = QVBoxLayout(press_page)
        self.plot_press = self.make_plot("Давление", "гПа")
        self.plot_alt = self.make_plot("Высота", "м")
        self.curve_p = self.plot_press.plot([], [], pen=pg.mkPen("#9467bd", width=2), name="Фактическое")
        self.curve_p_sea = self.plot_press.plot([], [], pen=pg.mkPen("#17becf", width=2), name="На уровне моря")
        self.plot_press.addLegend()
        self.curve_alt = self.plot_alt.plot([], [], pen=pg.mkPen("#ff7f0e", width=2))
        press_lay.addWidget(self.plot_press)
        press_lay.addWidget(self.plot_alt)

        tabs = QTabWidget()
        tabs.addTab(self.plot_temp, "Температура и влажность")
        tabs.addTab(press_page, "Давление и высота")

        self.raw_label = QLabel("Последняя строка от Arduino: —")
        self.raw_label.setStyleSheet("color: #666; font-size: 11px;")

        central = QWidget()
        lay = QVBoxLayout(central)
        lay.addLayout(top)
        lay.addLayout(corr)
        lay.addLayout(tiles_lay)
        lay.addWidget(tabs, 1)
        lay.addWidget(self.raw_label)
        self.setCentralWidget(central)

        self.setStatusBar(QStatusBar())
        self.statusBar().showMessage("Выберите COM-порт и нажмите «Подключить»")

        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.update_status)
        self.timer.start()

    def make_plot(self, title, unit):
        p = pg.PlotWidget(axisItems={"bottom": ElapsedAxis(self.t0, orientation="bottom")})
        p.setBackground("w")
        p.showGrid(x=True, y=True, alpha=0.3)
        p.setTitle(title)
        p.setLabel("left", unit)
        p.setLabel("bottom", "Время")
        return p

    def refresh_ports(self):
        current = self.port_box.currentText()
        self.port_box.clear()
        ports = serial.tools.list_ports.comports()
        for p in ports:
            self.port_box.addItem(p.device, p.description)
        if current in [self.port_box.itemText(i) for i in range(self.port_box.count())]:
            self.port_box.setCurrentText(current)
        self.statusBar().showMessage(f"Найдено портов: {len(ports)}")

    def toggle_connection(self):
        if self.worker and self.worker.isRunning():
            self.worker.stop()
            self.worker = None
            self.connect_btn.setText("Подключить")
            self.port_box.setEnabled(True)
            self.baud_box.setEnabled(True)
            return
        port = self.port_box.currentText()
        if not port:
            self.statusBar().showMessage("COM-порт не выбран")
            return
        self.packets = 0
        self.ts.clear()
        for d in self.series.values():
            d.clear()
        self.worker = SerialWorker(port, int(self.baud_box.currentText()), self)
        self.worker.data.connect(self.on_data)
        self.worker.raw_line.connect(lambda s: self.raw_label.setText(f"Последняя строка от Arduino: {s}"))
        self.worker.status.connect(self.statusBar().showMessage)
        self.worker.finished.connect(lambda: self.connect_btn.setText("Подключить"))
        self.worker.start()
        self.connect_btn.setText("Отключить")
        self.port_box.setEnabled(False)
        self.baud_box.setEnabled(False)

    def toggle_log(self, checked):
        if checked:
            path, _ = QFileDialog.getSaveFileName(
                self, "Файл лога CSV", f"sensor_{time.strftime('%Y%m%d_%H%M%S')}.csv",
                "CSV (*.csv)"
            )
            if not path:
                self.log_btn.setChecked(False)
                return
            self.csv_file = open(path, "w", newline="", encoding="utf-8-sig")
            self.csv_writer = csv.writer(self.csv_file, delimiter=";")
            self.csv_writer.writerow([
                "time", "T_BMP_C", "P_hPa", "P_sea_hPa", "ALT_m", "T_AHT_C", "RH_pct", "altitude_setting_m"
            ])
            self.statusBar().showMessage(f"Запись в {path}")
        else:
            if self.csv_file:
                self.csv_file.close()
                self.csv_file = None
                self.csv_writer = None
            self.log_btn.setText("Запись CSV: выкл")

    def on_data(self, d):
        now = time.time()
        self.packets += 1
        self.last_rx = now

        # Плитки обновляем сразу по любым пришедшим полям
        for key, value in d.items():
            if key in self.tiles:
                self.tiles[key].set_value(value, 1 if key == "RH" else 2)

        # Объединяем частичные строки (BMP/AHT/DATA) в одну точку,
        # иначе длины X/Y расходятся и график ломается.
        self.pending.update(d)
        is_full = all(k in self.pending for k in ("T_BMP", "P", "ALT", "T_AHT", "RH"))
        should_flush = is_full or (now - self.last_commit >= 1.2)
        if not should_flush:
            return

        point = dict(self.pending)
        self.pending = {}
        self.last_commit = now

        # Коррекция давления на уровень моря для Владивостока (или заданной высоты)
        altitude_m = float(self.altitude_box.value())
        p = point.get("P", float("nan"))
        temp_for_calc = point.get("T_BMP", float("nan"))
        if temp_for_calc != temp_for_calc:  # NaN
            temp_for_calc = point.get("T_AHT", 15.0)
        if temp_for_calc != temp_for_calc:
            temp_for_calc = 15.0
        point["P_SEA"] = pressure_to_sea_level(p, altitude_m, temp_for_calc)
        self.tiles["P_SEA"].set_value(point["P_SEA"], 2)

        self.ts.append(now - self.t0)
        for k in self.series:
            self.series[k].append(point.get(k, float("nan")))

        if self.csv_writer:
            self.csv_writer.writerow([
                time.strftime("%Y-%m-%d %H:%M:%S"),
                point.get("T_BMP", ""), point.get("P", ""), point.get("P_SEA", ""),
                point.get("ALT", ""), point.get("T_AHT", ""), point.get("RH", ""),
                altitude_m,
            ])
            self.csv_file.flush()

        self.redraw()

    def fit_plot(self, plot, keys, default_pad=2.0):
        vals = [v for k in keys for v in self.series[k] if v == v]
        if vals:
            lo, hi = min(vals), max(vals)
            pad = max(default_pad, (hi - lo) * 0.15)
            plot.setYRange(lo - pad, hi + pad)
        if self.ts:
            x0, x1 = self.ts[0], self.ts[-1]
            if x1 - x0 < 10:
                x1 = x0 + 10
            plot.setXRange(x0, x1, padding=0.02)

    def redraw(self):
        x = list(self.ts)
        self.curve_tbmp.setData(x, list(self.series["T_BMP"]))
        self.curve_taht.setData(x, list(self.series["T_AHT"]))
        self.curve_rh.setData(x, list(self.series["RH"]))
        self.curve_p.setData(x, list(self.series["P"]))
        self.curve_p_sea.setData(x, list(self.series["P_SEA"]))
        self.curve_alt.setData(x, list(self.series["ALT"]))

        self.fit_plot(self.plot_temp, ("T_BMP", "T_AHT", "RH"))
        self.fit_plot(self.plot_press, ("P", "P_SEA"))
        self.fit_plot(self.plot_alt, ("ALT",))

    def update_status(self):
        if not (self.worker and self.worker.isRunning()):
            return
        age = time.time() - self.last_rx if self.last_rx else 999
        if age > 3:
            self.statusBar().showMessage("Нет данных от Arduino > 3 с — проверьте подключение")
        else:
            self.statusBar().showMessage(f"Пакетов: {self.packets} · последний: {age:.0f} с назад")
        if self.csv_writer:
            self.log_btn.setText("Запись CSV: ВКЛ")

    def closeEvent(self, event):
        if self.worker and self.worker.isRunning():
            self.worker.stop()
        if self.csv_file:
            self.csv_file.close()
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    w = Monitor()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
