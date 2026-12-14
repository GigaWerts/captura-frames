#!/usr/bin/env python3
"""GTK window: drag videos to extract random frames (GPU + CPU)."""

import os
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk

import capture_frames

CSS = b"""
.drop-zone {
  border-radius: 12px;
  padding: 28px 16px;
  background-color: alpha(@theme_fg_color, 0.08);
  border: 1px solid alpha(@theme_fg_color, 0.15);
}
.drop-zone.over {
  background-color: alpha(@theme_selected_bg_color, 0.35);
}
"""


def uri_to_path(uri: str) -> str:
    if uri.startswith("file:"):
        return urllib.parse.unquote(urllib.parse.urlparse(uri).path)
    return uri


class CapturaApp(Gtk.Window):
    def __init__(self, initial):
        super().__init__(title="Capturar frames")
        self.config = capture_frames.load_config()

        width = int(self.config.get("largura", 680) or 680)
        height = int(self.config.get("altura", 700) or 700)
        self.set_default_size(width, height)
        self.set_border_width(16)
        self.set_position(Gtk.WindowPosition.CENTER)
        self.set_icon_name("video-x-generic")
        self.connect("destroy", self.on_destroy)

        self.queue = []
        self.busy = False
        self.captures_dir = None

        self.interval = float(
            self.config.get("intervalo", capture_frames.DEFAULT_INTERVAL)
        )
        self.quality = int(
            self.config.get("qualidade", capture_frames.DEFAULT_QUALITY)
        )
        self.use_gpu = bool(self.config.get("usar_gpu", True))

        screen = Gdk.Screen.get_default()
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.add(root)

        self.drop = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.drop.set_halign(Gtk.Align.FILL)
        self.drop.get_style_context().add_class("drop-zone")
        title = Gtk.Label()
        title.set_markup(
            "<span size='x-large' weight='bold'>"
            "Arraste um ou mais vídeos aqui</span>"
        )
        title.set_halign(Gtk.Align.CENTER)
        hint = Gtk.Label(
            label=(
                f"A cada {self.interval:g} segundos é sorteado 1 frame. "
                "A pasta captures fica ao lado do vídeo."
            )
        )
        hint.set_halign(Gtk.Align.CENTER)
        hint.get_style_context().add_class("dim-label")
        mode = "GPU (CUDA) + CPU" if self.use_gpu else "CPU"
        self.mode_hint = Gtk.Label(label=f"Aceleração: {mode}")
        self.mode_hint.set_halign(Gtk.Align.CENTER)
        self.mode_hint.get_style_context().add_class("dim-label")
        self.drop.pack_start(title, False, False, 0)
        self.drop.pack_start(hint, False, False, 0)
        self.drop.pack_start(self.mode_hint, False, False, 0)
        root.pack_start(self.drop, False, False, 0)

        buttons = Gtk.Box(spacing=8)
        choose = Gtk.Button(label="Escolher vídeos…")
        choose.connect("clicked", self.on_choose)
        self.open_btn = Gtk.Button(label="Abrir pasta captures")
        self.open_btn.connect("clicked", self.on_open_folder)
        buttons.pack_start(choose, False, False, 0)
        buttons.pack_start(self.open_btn, False, False, 0)
        root.pack_start(buttons, False, False, 0)

        self.status = Gtk.Label(label="Pronto.", xalign=0)
        root.pack_start(self.status, False, False, 0)

        self.progress = Gtk.ProgressBar()
        root.pack_start(self.progress, False, False, 0)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)
        self.logview = Gtk.TextView()
        self.logview.set_editable(False)
        self.logview.set_cursor_visible(False)
        self.logview.set_monospace(True)
        self.logview.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.logbuf = self.logview.get_buffer()
        scroll.add(self.logview)
        root.pack_start(scroll, True, True, 0)

        for widget in (self, self.drop, self.logview):
            self._enable_drop(widget)

        self.show_all()
        if initial:
            self.enqueue(initial)

    def on_destroy(self, _widget):
        width, height = self.get_size()
        if width > 0 and height > 0:
            self.config["largura"] = width
            self.config["altura"] = height
            self.config.setdefault("intervalo", self.interval)
            self.config.setdefault("qualidade", self.quality)
            self.config.setdefault("usar_gpu", self.use_gpu)
            capture_frames.save_config(self.config)
        Gtk.main_quit()

    def _enable_drop(self, widget):
        widget.drag_dest_set(
            Gtk.DestDefaults.MOTION | Gtk.DestDefaults.DROP,
            [Gtk.TargetEntry.new("text/uri-list", 0, 0)],
            Gdk.DragAction.COPY,
        )
        widget.connect("drag-motion", self.on_motion)
        widget.connect("drag-leave", self.on_leave)
        widget.connect("drag-data-received", self.on_drop)

    def on_motion(self, _widget, _context, _x, _y, _time):
        self.drop.get_style_context().add_class("over")
        return True

    def on_leave(self, _widget, _context, _time):
        self.drop.get_style_context().remove_class("over")

    def on_drop(self, _widget, _context, _x, _y, data, _info, _time):
        self.drop.get_style_context().remove_class("over")
        paths = [uri_to_path(uri) for uri in data.get_uris()]
        self.enqueue(paths)

    def on_choose(self, _button):
        dialog = Gtk.FileChooserNative.new(
            "Escolher vídeos",
            self,
            Gtk.FileChooserAction.OPEN,
            "Abrir",
            "Cancelar",
        )
        dialog.set_select_multiple(True)
        video = Gtk.FileFilter()
        video.set_name("Vídeos")
        video.add_mime_type("video/*")
        dialog.add_filter(video)
        any_file = Gtk.FileFilter()
        any_file.set_name("Todos os arquivos")
        any_file.add_pattern("*")
        dialog.add_filter(any_file)
        if dialog.run() == Gtk.ResponseType.ACCEPT:
            self.enqueue(dialog.get_filenames())
        dialog.destroy()

    def on_open_folder(self, _button):
        if self.captures_dir is None or not self.captures_dir.is_dir():
            self._set_status("Ainda não há pasta captures. Arraste um vídeo primeiro.")
            return
        subprocess.Popen(["xdg-open", str(self.captures_dir)])

    def enqueue(self, paths):
        added = 0
        for raw in paths:
            path = os.path.abspath(raw)
            if os.path.isfile(path):
                if path not in self.queue:
                    self.queue.append(path)
                self.captures_dir = Path(path).resolve().parent / "captures"
                added += 1
            else:
                self.log(f"[AVISO] Ignorado (não é arquivo): {raw}")
        if added:
            self.kick()

    def kick(self):
        if self.busy or not self.queue:
            self._set_status("Pronto." if not self.busy else "Processando…")
            return
        batch = self.queue[:]
        self.queue.clear()
        self.busy = True
        self.captures_dir = Path(batch[-1]).resolve().parent / "captures"
        self.progress.set_fraction(0.0)
        self._set_status(f"Processando {len(batch)} vídeo(s)…")
        threading.Thread(target=self._run, args=(batch,), daemon=True).start()

    def _run(self, batch):
        try:
            code = capture_frames.capture_videos(
                batch,
                interval=self.interval,
                quality=self.quality,
                use_gpu=self.use_gpu,
                log=self.log,
                progress=self._on_progress,
            )
        except Exception as exc:  # keep the GUI alive on unexpected errors
            self.log(f"[ERRO] {exc}")
            code = 1
        GLib.idle_add(self._done, code)

    def _on_progress(self, done, total, text):
        def update():
            self.progress.set_fraction(done / total if total else 0.0)
            self._set_status(f"Extraindo frames — {text}")
            return False

        GLib.idle_add(update)

    def _done(self, code):
        self.busy = False
        if code != 0:
            self.log(f"Finalizado com erros (código {code}).")
        self.progress.set_fraction(0.0)
        self._set_status("Pronto.")
        self.kick()
        return False

    def log(self, text):
        GLib.idle_add(self._append, text)

    def _append(self, text):
        end = self.logbuf.get_end_iter()
        self.logbuf.insert(end, text + "\n")
        mark = self.logbuf.create_mark(None, self.logbuf.get_end_iter(), False)
        self.logview.scroll_to_mark(mark, 0.0, False, 0.0, 1.0)
        return False

    def _set_status(self, text):
        self.status.set_text(text)
        return False


def main(argv):
    paths = [uri_to_path(arg) for arg in argv]
    CapturaApp(paths)
    Gtk.main()


if __name__ == "__main__":
    main(sys.argv[1:])
