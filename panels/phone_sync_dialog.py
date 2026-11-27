"""Sync with a phone: switch sharing on, pair a phone with a code, see and remove the phones that are paired.

Not modal, so the music keeps playing. The work is in integrations/phone_sync.py; this only shows its state, once a second
while it is open, and sends what the person chose back.
"""
from __future__ import annotations

import threading
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QCheckBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
                               QMessageBox, QPushButton, QVBoxLayout)

from integrations import firewall

_open: list = []          # the window that is open, so that the menu raises it instead of making a second


def open_phone_sync(parent, sync):
    if _open and _open[0].isVisible():
        _open[0].raise_()
        _open[0].activateWindow()
        return _open[0]
    dlg = PhoneSyncDialog(parent, sync)
    _open[:] = [dlg]
    dlg.show()
    return dlg


def _ago(t: int) -> str:
    if not t:
        return "never connected"
    d = max(0, int(time.time()) - t)
    if d < 90:
        return "connected just now"
    if d < 3600:
        return "last connected %d minutes ago" % (d // 60)
    if d < 86400:
        return "last connected %d hours ago" % (d // 3600)
    return "last connected %d days ago" % (d // 86400)


class PhoneSyncDialog(QDialog):
    def __init__(self, parent, sync):
        super().__init__(parent)
        self._sync = sync
        self.setWindowTitle("Sync with a phone")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setMinimumWidth(460)
        lay = QVBoxLayout(self)
        lay.setSpacing(10)

        intro = QLabel("Share this library with AudioCrate on a phone over your home network. The phone plays the songs "
                       "and videos from here, can keep some of them for offline, and the playlists and what you listened "
                       "to go both ways. Only devices on your own network can connect, and only phones you pair.")
        intro.setWordWrap(True)
        lay.addWidget(intro)

        self._on = QCheckBox("Share this library with phones on my network")
        self._on.toggled.connect(self._toggled)
        lay.addWidget(self._on)

        row = QHBoxLayout()
        row.addWidget(QLabel("Name phones see:"))
        self._name = QLineEdit()
        self._name.setPlaceholderText(sync.core.config.name)
        self._name.editingFinished.connect(self._renamed)
        row.addWidget(self._name, 1)
        lay.addLayout(row)

        away = QHBoxLayout()
        away.addWidget(QLabel("Address away from home:"))
        self._away = QLineEdit(sync.core.config.data.get("away", ""))
        self._away.setPlaceholderText("optional, https://music.example.com")
        self._away.setToolTip("Where this computer can be reached from the internet, for example through a Cloudflare Tunnel or "
                              "Tailscale. Phones that are paired take it over and use it when they are not on your network. "
                              "A phone cannot pair through it, only at home.")
        self._away.editingFinished.connect(self._away_set)
        away.addWidget(self._away, 1)
        lay.addLayout(away)

        self._status = QLabel()
        self._status.setWordWrap(True)
        self._status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(self._status)

        lay.addWidget(self._head("Pair a phone"))
        self._pair_help = QLabel("On the phone: AudioCrate, Settings, Connections, Add a computer. It finds this computer by "
                                 "itself. Then type the code that shows here.")
        self._pair_help.setWordWrap(True)
        lay.addWidget(self._pair_help)
        self._code = QLabel("")
        f = QFont(self.font())
        f.setPointSizeF(f.pointSizeF() * 2.4)
        f.setBold(True)
        self._code.setFont(f)
        self._code.setAlignment(Qt.AlignCenter)
        self._code.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(self._code)
        self._pair = QPushButton("Show a pairing code")
        self._pair.clicked.connect(self._new_code)
        lay.addWidget(self._pair)

        port = sync.core.status()["port"]
        self._fw_plan = firewall.plan(port)
        self._firewall = QLabel("The phone cannot find this computer? A firewall%s may be blocking it. It has to let the phone "
                                "reach port %d from your own network." % (" (%s)" % self._fw_plan[0] if self._fw_plan else "", port))
        self._firewall.setWordWrap(True)
        self._firewall.setEnabled(False)
        lay.addWidget(self._firewall)
        self._allow = QPushButton("Allow phones on my network")
        self._allow.clicked.connect(self._open_firewall)
        lay.addWidget(self._allow)
        self._fw_result: list = []

        lay.addWidget(self._head("Paired phones"))
        self._list = QListWidget()
        self._list.setMinimumHeight(90)
        self._list.itemSelectionChanged.connect(self._select)
        lay.addWidget(self._list)
        self._remove = QPushButton("Remove the selected phone")
        self._remove.setEnabled(False)
        self._remove.clicked.connect(self._forget)
        lay.addWidget(self._remove)

        close = QPushButton("Close")
        close.clicked.connect(self.close)
        lay.addWidget(close, 0, Qt.AlignRight)

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._refresh)
        self._timer.start()
        self._refresh()

    @staticmethod
    def _head(text):
        lbl = QLabel(text)
        f = lbl.font()
        f.setBold(True)
        lbl.setFont(f)
        return lbl

    # what the person does
    def _toggled(self, on: bool):
        if not self._sync.set_enabled(on):
            self._on.blockSignals(True)
            self._on.setChecked(False)
            self._on.blockSignals(False)
        self._refresh()

    def _renamed(self):
        name = self._name.text().strip()
        if name != self._sync.core.config.data.get("name", ""):
            self._sync.core.config.data["name"] = name
            self._sync.core.config.save()
            self._sync.core.wake.set()

    def _away_set(self):
        url = self._away.text().strip().rstrip("/")
        if url and not url.startswith("https://"):
            QMessageBox.warning(self, "Address away from home", "The address has to start with https://, so that the login is "
                                "not sent in the open.")
            self._away.setText(self._sync.core.config.data.get("away", ""))
            return
        if url != self._sync.core.config.data.get("away", ""):
            self._sync.core.config.data["away"] = url
            self._sync.core.config.save()

    def _open_firewall(self):
        self._allow.setEnabled(False)
        self._allow.setText("Waiting for the password prompt…")
        port = self._sync.core.status()["port"]
        threading.Thread(target=lambda: self._fw_result.append(firewall.allow(port)), daemon=True).start()

    def _new_code(self):
        if self._sync.core.running:
            self._sync.core.new_code()
        self._refresh()

    def _select(self):
        self._remove.setEnabled(bool(self._list.selectedItems()))

    def _forget(self):
        item = next(iter(self._list.selectedItems()), None)
        if item is None:
            return
        ans = QMessageBox.question(self, "Remove phone", "Remove %s? It stops syncing until it is paired again."
                                   % item.data(Qt.UserRole + 1), QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ans == QMessageBox.Yes:
            self._sync.core.forget(item.data(Qt.UserRole))
            self._refresh()

    # what is shown
    def _refresh(self):
        st = self._sync.core.status()
        running = st["running"]
        self._on.blockSignals(True)
        self._on.setChecked(running or bool(self._sync.core.config.data.get("enabled") and not st["error"]))
        self._on.blockSignals(False)
        show = running and not st["devices"]
        self._firewall.setVisible(show)
        self._allow.setVisible(show and self._fw_plan is not None)
        if self._fw_result:
            ok, msg = self._fw_result.pop()
            self._allow.setEnabled(True)
            self._allow.setText("Allow phones on my network")
            if ok:
                self._firewall.setText(msg + " Add the computer on the phone again.")
            else:
                QMessageBox.warning(self, "Firewall", msg)
        self._pair.setEnabled(running)
        self._pair_help.setEnabled(running)
        if st["error"]:
            self._status.setText(st["error"])
        elif not running:
            self._status.setText("Sharing is off.")
        elif not st["scanned"]:
            self._status.setText("Looking through the library…")
        else:
            where = ", ".join(st["addresses"]) or "this computer's address on the network"
            self._status.setText("Sharing %d songs and videos as “%s”. Reachable at %s." % (st["tracks"], st["name"], where))
        self._code.setText(("%s %s" % (st["code"][:3], st["code"][3:])) if st["code"] else "")
        self._pair.setText("Show a new pairing code" if st["code"] else "Show a pairing code")
        keep = [i.data(Qt.UserRole) for i in self._list.selectedItems()]
        self._list.clear()
        for d in st["devices"]:
            it = QListWidgetItem("%s  ·  %s" % (d["name"], _ago(d["seen"])))
            it.setData(Qt.UserRole, d["id"])
            it.setData(Qt.UserRole + 1, d["name"])
            self._list.addItem(it)
            if d["id"] in keep:
                it.setSelected(True)
        if not st["devices"]:
            self._list.addItem(QListWidgetItem("No phone is paired yet."))
            self._list.item(0).setFlags(Qt.NoItemFlags)
