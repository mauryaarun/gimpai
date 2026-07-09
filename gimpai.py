#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# GimpAI Diffusion Plugin for GIMP 3.x
# Enhanced features:
#   1. Optional second CLIP model for dual-CLIP architectures (Flux, SD3)
#   2. CLIP type selector (sdxl, flux, sd3, sd1x, etc.)
#   3. Simplified 3-tab GUI (Generate, Models, Server)
#   4. Robust multi-method PNG export (file_save → PDB → raw pixels → GEGL)
#
import sys
import os
import json
import struct
import zlib
import urllib.request
import urllib.parse
import urllib.error
import tempfile
import threading
import time
import logging
import gi

# --- DEBUGGING ---
log_file = os.path.join(tempfile.gettempdir(), "gimpai_plugin.log")
logging.basicConfig(
    filename=log_file,
    level=logging.DEBUG,
    format='%(asctime)s - %(levelname)s - %(message)s',
)
logging.debug("=== Plugin script loaded into memory ===")

gi.require_version('Gimp', '3.0')
from gi.repository import Gimp
gi.require_version('GimpUi', '3.0')
from gi.repository import GimpUi
gi.require_version('Gegl', '0.4')
from gi.repository import Gegl
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk
gi.require_version('Gio', '2.0')
from gi.repository import Gio
gi.require_version('GLib', '2.0')
from gi.repository import GLib


# ---------------------------------------------------------------------------
# Robust image/drawable resolver for GIMP 3.2
# ---------------------------------------------------------------------------
def _get_active_image_and_drawable():
    """Fetch the currently active image + drawable in GIMP 3.2."""
    image = None
    drawable = None
    # GIMP 3.2 removed Gimp.image_list(); try multiple approaches
    for getter in (
        lambda: Gimp.image_list(),
        lambda: [Gimp.context_get_image()] if Gimp.context_get_image() else [],
        lambda: [],
    ):
        try:
            images = getter()
            if images:
                image = images[0]
                break
        except Exception:
            continue
    if image is None:
        return None, None
    for attr in ("get_selected_layers", "get_layers"):
        fn = getattr(image, attr, None)
        if fn:
            try:
                res = fn()
                if res and len(res) > 0:
                    drawable = res[0]
                    break
            except Exception:
                continue
    if drawable is None:
        try:
            drawable = image.get_active_layer()
        except Exception:
            pass
    return image, drawable


# ---------------------------------------------------------------------------
# Minimal PNG writer (no external dependencies)
# ---------------------------------------------------------------------------
def _write_raw_png(out_path, width, height, rgba_bytes, bit_depth=8):
    """Write RGBA pixel data as a PNG file using only stdlib."""
    row_stride = width * 4
    # Prepend filter byte (0 = None) to each row
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        raw.extend(rgba_bytes[y * row_stride:(y + 1) * row_stride])
    compressed = zlib.compress(bytes(raw), 9)

    def chunk(ctype, data):
        c = ctype + data
        crc = struct.pack('>I', zlib.crc32(c) & 0xFFFFFFFF)
        return struct.pack('>I', len(data)) + c + crc

    png = b'\x89PNG\r\n\x1a\n'
    png += chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, bit_depth, 6, 0, 0, 0))
    png += chunk(b'IDAT', compressed)
    png += chunk(b'IEND', b'')
    with open(out_path, 'wb') as f:
        f.write(png)


class GimpAiDockablePlugin(Gimp.PlugIn):
    """Persistent dockable panel that drives a ComfyUI backend."""

    _processed_files = set()

    # ------------------------------------------------------------------
    # GIMP procedure registration
    # ------------------------------------------------------------------
    def do_query_procedures(self):
        return ['gimpai-docker-panel']

    def do_create_procedure(self, name):
        if name != 'gimpai-docker-panel':
            return None
        procedure = Gimp.ImageProcedure.new(
            self, name, Gimp.PDBProcType.PLUGIN, self.run_docker, None
        )
        procedure.set_documentation(
            "GimpAI Diffusion Panel",
            "Persistent dockable docker UI panel to control ComfyUI.",
            name,
        )
        procedure.set_menu_label("GimpAI Control Panel")
        procedure.set_image_types("*")
        procedure.add_menu_path("<Image>/Extensions/")
        return procedure

    # ==================================================================
    # Main UI builder
    # ==================================================================
    def run_docker(self, procedure, run_mode, image, drawables, args, run_data):
        logging.debug(f"run_docker called! run_mode: {run_mode}")
        if run_mode != Gimp.RunMode.INTERACTIVE:
            return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, None)

        self._initial_image = image
        self._initial_drawables = list(drawables) if drawables else []

        try:
            GimpUi.init("gimpai-docker-panel")
        except Exception as e:
            logging.error(f"Failed to init GimpUi: {e}")
            return procedure.new_return_values(
                Gimp.PDBStatusType.EXECUTION_ERROR, GLib.Error()
            )

        # --- Window ---
        window = GimpUi.Dialog(use_header_bar=True)
        window.set_title("GimpAI Diffusion")
        window.set_default_size(400, 720)
        window.connect("response", lambda d, r: Gtk.main_quit())
        content_area = window.get_content_area()

        notebook = Gtk.Notebook()
        notebook.set_scrollable(True)
        content_area.pack_start(notebook, True, True, 0)

        # ================================================================
        # TAB 1 — GENERATE  (prompts + sampling + action button)
        # ================================================================
        tab1 = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        tab1.set_border_width(10)

        scroll1 = Gtk.ScrolledWindow()
        scroll1.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        # Mode
        mode_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        mode_box.pack_start(Gtk.Label(label="Mode:"), False, False, 0)
        self.mode_combo = Gtk.ComboBoxText()
        self.mode_combo.append("txt2img", "Text → Image (new layer)")
        self.mode_combo.append("img2img", "Image → Image (edit active)")
        self.mode_combo.set_active(0)
        mode_box.pack_start(self.mode_combo, True, True, 0)
        tab1.pack_start(mode_box, False, False, 0)

        # Positive prompt
        tab1.pack_start(Gtk.Label(label="Positive Prompt", xalign=0.0), False, False, 0)
        self.prompt_view = self._prompt_textview(
            "a high-tech cybernetic workspace, hyperrealistic, 8k resolution"
        )
        tab1.pack_start(self._wrap_scroll(self.prompt_view, 80), False, False, 0)

        # Negative prompt
        tab1.pack_start(Gtk.Label(label="Negative Prompt", xalign=0.0), False, False, 0)
        self.neg_prompt_view = self._prompt_textview(
            "blurry, low quality, distorted, watermark, text"
        )
        tab1.pack_start(self._wrap_scroll(self.neg_prompt_view, 60), False, False, 0)

        tab1.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 4)

        # --- Sampling grid ---
        grid_s = Gtk.Grid()
        grid_s.set_column_spacing(8)
        grid_s.set_row_spacing(6)

        self.steps_adj = Gtk.Adjustment(value=25, lower=1, upper=150, step_increment=1)
        steps_scale = Gtk.Scale(adjustment=self.steps_adj, orientation=Gtk.Orientation.HORIZONTAL)
        steps_scale.set_digits(0)
        self._add_to_grid(grid_s, 0, "Steps:", steps_scale)

        self.cfg_adj = Gtk.Adjustment(value=7.5, lower=1.0, upper=30.0, step_increment=0.5)
        cfg_scale = Gtk.Scale(adjustment=self.cfg_adj, orientation=Gtk.Orientation.HORIZONTAL)
        cfg_scale.set_digits(2)
        self._add_to_grid(grid_s, 1, "CFG:", cfg_scale)

        self.denoise_adj = Gtk.Adjustment(value=0.55, lower=0.0, upper=1.0, step_increment=0.05)
        denoise_scale = Gtk.Scale(adjustment=self.denoise_adj, orientation=Gtk.Orientation.HORIZONTAL)
        denoise_scale.set_digits(2)
        self._add_to_grid(grid_s, 2, "Denoise:", denoise_scale)

        # Sampler & scheduler
        samplers = [
            "euler", "euler_ancestral", "heun", "dpm_2", "dpm_2_ancestral",
            "lms", "dpmpp_2s_ancestral", "dpmpp_sde", "dpmpp_2m",
            "dpmpp_2m_sde", "dpmpp_3m_sde", "lcm", "ddim", "uni_pc",
        ]
        self.sampler_combo = Gtk.ComboBoxText()
        for s in samplers:
            self.sampler_combo.append(s, s)
        self.sampler_combo.set_active(0)
        self._add_to_grid(grid_s, 3, "Sampler:", self.sampler_combo)

        schedulers = ["normal", "karras", "exponential", "sgm_uniform", "simple", "ddim_uniform"]
        self.scheduler_combo = Gtk.ComboBoxText()
        for s in schedulers:
            self.scheduler_combo.append(s, s)
        self.scheduler_combo.set_active(0)
        self._add_to_grid(grid_s, 4, "Scheduler:", self.scheduler_combo)

        tab1.pack_start(grid_s, False, False, 0)

        # Dimensions
        size_grid = Gtk.Grid()
        size_grid.set_column_spacing(8)
        size_grid.set_row_spacing(6)
        self.width_spin = self._labeled_spin(size_grid, 0, "Width:", 512, 64, 8192, 64)
        self.height_spin = self._labeled_spin(size_grid, 1, "Height:", 512, 64, 8192, 64)
        self.batch_spin = self._labeled_spin(size_grid, 2, "Batch:", 1, 1, 16, 1)
        tab1.pack_start(size_grid, False, False, 0)

        # Seed
        seed_hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        seed_hbox.pack_start(Gtk.Label(label="Seed:"), False, False, 0)
        self.seed_entry = Gtk.Entry()
        self.seed_entry.set_text("-1")
        self.seed_entry.set_width_chars(14)
        seed_hbox.pack_start(self.seed_entry, True, True, 0)
        self.random_seed_chk = Gtk.CheckButton(label="Random")
        self.random_seed_chk.set_active(True)
        seed_hbox.pack_start(self.random_seed_chk, False, False, 0)
        tab1.pack_start(seed_hbox, False, False, 0)

        scroll1.add(tab1)

        # Generate button + status (kept outside the scroll area)
        self.generate_btn = Gtk.Button(label="🚀 Generate / Apply Style")
        self.generate_btn.set_sensitive(False)
        self.generate_btn.set_margin_top(6)
        self.generate_btn.connect("clicked", self.on_generate)

        self.status_label = Gtk.Label(label="Idle.")
        self.status_label.set_xalign(0.0)
        self.status_label.set_line_wrap(True)

        tab1_outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        tab1_outer.set_border_width(10)
        tab1_outer.pack_start(scroll1, True, True, 0)
        tab1_outer.pack_start(self.generate_btn, False, False, 0)
        tab1_outer.pack_start(self.status_label, False, False, 0)
        notebook.append_page(tab1_outer, Gtk.Label(label="Generate"))

        # ================================================================
        # TAB 2 — MODELS
        # ================================================================
        tab2 = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        tab2.set_border_width(10)

        scroll2 = Gtk.ScrolledWindow()
        scroll2.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        # --- Model type ---
        mt_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        mt_box.pack_start(Gtk.Label(label="Model Type:"), False, False, 0)
        self.model_type_combo = Gtk.ComboBoxText()
        self.model_type_combo.append("checkpoint", "Checkpoint (SD 1.5 / SDXL)")
        self.model_type_combo.append("diffusion", "Diffusion (Flux, SD3, etc.)")
        self.model_type_combo.set_active(0)
        self.model_type_combo.connect("changed", self.on_model_type_changed)
        mt_box.pack_start(self.model_type_combo, True, True, 0)
        tab2.pack_start(mt_box, False, False, 0)

        # --- Main model grid ---
        grid2 = Gtk.Grid()
        grid2.set_column_spacing(8)
        grid2.set_row_spacing(6)

        # Checkpoint
        self.checkpoint_label = Gtk.Label(label="Checkpoint:")
        self.checkpoint_label.set_xalign(0.0)
        grid2.attach(self.checkpoint_label, 0, 0, 1, 1)
        self.model_combo = Gtk.ComboBoxText()
        grid2.attach(self.model_combo, 1, 0, 1, 1)

        # Diffusion model (hidden initially)
        self.diffusion_model_label = Gtk.Label(label="Diffusion Model:")
        self.diffusion_model_label.set_xalign(0.0)
        self._hide_initially(self.diffusion_model_label)
        grid2.attach(self.diffusion_model_label, 0, 1, 1, 1)
        self.diffusion_model_combo = Gtk.ComboBoxText()
        self._hide_initially(self.diffusion_model_combo)
        grid2.attach(self.diffusion_model_combo, 1, 1, 1, 1)

        # VAE
        self.vae_label = Gtk.Label(label="VAE (optional):")
        self.vae_label.set_xalign(0.0)
        grid2.attach(self.vae_label, 0, 2, 1, 1)
        self.vae_combo = Gtk.ComboBoxText()
        grid2.attach(self.vae_combo, 1, 2, 1, 1)

        # ── CLIP section ──
        clip_sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        grid2.attach(clip_sep, 0, 3, 2, 1)

        # CLIP 1
        self.clip_label = Gtk.Label(label="CLIP 1 (optional):")
        self.clip_label.set_xalign(0.0)
        grid2.attach(self.clip_label, 0, 4, 1, 1)
        self.clip_combo = Gtk.ComboBoxText()
        self.clip_combo.set_tooltip_text(
            "CLIP text encoder. For checkpoint models this is optional "
            "(overrides built-in CLIP). For diffusion models (Flux, SD3) it is required.\n\n"
            "⚠ You MUST select a real CLIP model file (e.g. clip_l.safetensors, "
            "t5xxl_fp16.safetensors). Language models like Qwen, LLaMA, etc. are NOT CLIP "
            "models and will cause shape-mismatch errors."
        )
        grid2.attach(self.clip_combo, 1, 4, 1, 1)

        # Use-second-CLIP checkbox
        self.use_second_clip_chk = Gtk.CheckButton(
            label="Use second CLIP  (dual-clip: e.g. Flux t5xxl + clip_l)"
        )
        self.use_second_clip_chk.set_tooltip_text(
            "Enable for dual-CLIP architectures. When disabled, CLIP 1 is used for both slots."
        )
        self.use_second_clip_chk.connect("toggled", self.on_use_second_clip_toggled)
        grid2.attach(self.use_second_clip_chk, 0, 5, 2, 1)

        # CLIP 2 (hidden until checkbox is toggled)
        self.clip2_label = Gtk.Label(label="CLIP 2:")
        self.clip2_label.set_xalign(0.0)
        self._hide_initially(self.clip2_label)
        grid2.attach(self.clip2_label, 0, 6, 1, 1)
        self.clip2_combo = Gtk.ComboBoxText()
        self._hide_initially(self.clip2_combo)
        grid2.attach(self.clip2_combo, 1, 6, 1, 1)

        # CLIP type
        self.clip_type_label = Gtk.Label(label="CLIP Type:")
        self.clip_type_label.set_xalign(0.0)
        grid2.attach(self.clip_type_label, 0, 7, 1, 1)
        self.clip_type_combo = Gtk.ComboBoxText()
        clip_types = [
            ("sdxl",    "SDXL"),
            ("flux",    "Flux"),
            ("sd3",     "Stable Diffusion 3"),
            ("sd1x",    "SD 1.x"),
            ("mochi",   "Mochi"),
            ("ltxv",    "LTXV"),
            ("pixart",  "PixArt"),
            ("cosmos",  "Cosmos"),
            ("chroma",  "Chroma"),
            ("wan",     "Wan"),
            ("hidream", "HiDream"),
        ]
        for ct_id, ct_label in clip_types:
            self.clip_type_combo.append(ct_id, ct_label)
        self.clip_type_combo.set_active_id("sdxl")
        self.clip_type_combo.set_tooltip_text(
            "Must match the CLIP model architecture.\n"
            "Flux → 'flux', SDXL → 'sdxl', SD3 → 'sd3', SD 1.5 → 'sd1x'\n\n"
            "Using the wrong CLIP type will cause a shape-mismatch error in ComfyUI."
        )
        grid2.attach(self.clip_type_combo, 1, 7, 1, 1)

        # CLIP hint label
        self.clip_hint_label = Gtk.Label()
        self.clip_hint_label.set_xalign(0.0)
        self.clip_hint_label.set_line_wrap(True)
        self.clip_hint_label.set_markup(
            '<span size="small" color="#888">'
            'Tip: For Flux models use clip_l.safetensors + t5xxl_fp16.safetensors '
            'with CLIP Type = "Flux".\n'
            'Do NOT use language models (Qwen, LLaMA, etc.) as CLIP — they are incompatible.'
            '</span>'
        )
        self._hide_initially(self.clip_hint_label)
        grid2.attach(self.clip_hint_label, 0, 8, 2, 1)

        tab2.pack_start(grid2, False, False, 0)

        # --- LoRA frame ---
        lora_frame = Gtk.Frame(label="LoRA")
        lora_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        lora_box.set_border_width(8)

        lora_grid = Gtk.Grid()
        lora_grid.set_column_spacing(8)
        lora_grid.set_row_spacing(6)
        self.lora_combo = Gtk.ComboBoxText()
        self._add_to_grid(lora_grid, 0, "LoRA:", self.lora_combo)
        self.lora_model_adj = Gtk.Adjustment(value=1.0, lower=-10.0, upper=10.0, step_increment=0.05)
        lora_model_scale = Gtk.Scale(
            adjustment=self.lora_model_adj, orientation=Gtk.Orientation.HORIZONTAL
        )
        lora_model_scale.set_digits(2)
        self._add_to_grid(lora_grid, 1, "Model:", lora_model_scale)
        self.lora_clip_adj = Gtk.Adjustment(value=1.0, lower=-10.0, upper=10.0, step_increment=0.05)
        lora_clip_scale = Gtk.Scale(
            adjustment=self.lora_clip_adj, orientation=Gtk.Orientation.HORIZONTAL
        )
        lora_clip_scale.set_digits(2)
        self._add_to_grid(lora_grid, 2, "CLIP:", lora_clip_scale)
        lora_box.pack_start(lora_grid, False, False, 0)
        lora_frame.add(lora_box)
        tab2.pack_start(lora_frame, False, False, 0)

        # Refresh
        refresh_btn = Gtk.Button(label="🔄 Refresh Models from Server")
        refresh_btn.connect("clicked", lambda b: self.on_refresh_models())
        tab2.pack_start(refresh_btn, False, False, 8)

        scroll2.add(tab2)
        notebook.append_page(scroll2, Gtk.Label(label="Models"))

        # ================================================================
        # TAB 3 — SERVER
        # ================================================================
        tab3 = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        tab3.set_border_width(10)
        tab3.pack_start(Gtk.Label(label="ComfyUI Server URL", xalign=0.0), False, False, 0)
        self.url_entry = Gtk.Entry()
        self.url_entry.set_text("http://127.0.0.1:8188")
        tab3.pack_start(self.url_entry, False, False, 0)
        self.connect_btn = Gtk.Button(label="Connect")
        self.connect_btn.connect("clicked", self.on_connect_server)
        tab3.pack_start(self.connect_btn, False, False, 0)
        self.conn_status_label = Gtk.Label()
        self.conn_status_label.set_xalign(0.0)
        self.conn_status_label.set_markup("<span color='gray'>● Unknown</span>")
        tab3.pack_start(self.conn_status_label, False, False, 0)
        notebook.append_page(tab3, Gtk.Label(label="Server"))

        # ================================================================
        # Show & init
        # ================================================================
        window.show_all()
        logging.debug("Window shown. Starting Gtk.main().")

        self._sync_canvas_dimensions()
        self.on_connect_server()
        Gtk.main()
        logging.debug("Gtk.main() finished.")
        return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, None)

    # ------------------------------------------------------------------
    # UI callback handlers
    # ------------------------------------------------------------------
    def on_model_type_changed(self, combo):
        """Toggle model / CLIP / VAE visibility & labels based on model type."""
        model_type = combo.get_active_id()
        if model_type == "checkpoint":
            self.model_combo.set_visible(True)
            self.checkpoint_label.set_visible(True)
            self.diffusion_model_combo.set_visible(False)
            self.diffusion_model_label.set_visible(False)
            self.clip_label.set_text("CLIP 1 (optional):")
            self.vae_label.set_text("VAE (optional):")
            self.clip_type_combo.set_active_id("sdxl")
            self.clip_hint_label.set_visible(False)
        else:
            self.model_combo.set_visible(False)
            self.checkpoint_label.set_visible(False)
            self.diffusion_model_combo.set_visible(True)
            self.diffusion_model_label.set_visible(True)
            self.clip_label.set_text("CLIP 1 (required):")
            self.vae_label.set_text("VAE (required):")
            self.clip_type_combo.set_active_id("flux")
            self.clip_hint_label.set_visible(True)

    def on_use_second_clip_toggled(self, chk):
        """Show / hide the second CLIP dropdown."""
        active = chk.get_active()
        self.clip2_label.set_visible(active)
        self.clip2_combo.set_visible(active)

    # ------------------------------------------------------------------
    # UI helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _hide_initially(widget):
        """Mark widget so that show_all() will NOT reveal it."""
        widget.set_no_show_all(True)
        widget.set_visible(False)

    def _sync_canvas_dimensions(self):
        """Auto-match resolution to the active canvas."""
        img, _ = _get_active_image_and_drawable()
        if img is None and self._initial_image is not None:
            img = self._initial_image
        if img:
            w = img.get_width()
            h = img.get_height()
            logging.debug(f"Auto-detected canvas size: {w}x{h}")
            self.width_spin.set_value(w)
            self.height_spin.set_value(h)

    def _add_to_grid(self, grid, row, label_text, widget):
        lbl = Gtk.Label(label=label_text)
        lbl.set_xalign(0.0)
        grid.attach(lbl, 0, row, 1, 1)
        grid.attach(widget, 1, row, 1, 1)

    def _labeled_spin(self, grid, row, label_text, value, lo, hi, step):
        lbl = Gtk.Label(label=label_text)
        lbl.set_xalign(0.0)
        grid.attach(lbl, 0, row, 1, 1)
        spin = Gtk.SpinButton()
        spin.set_adjustment(Gtk.Adjustment(value=value, lower=lo, upper=hi, step_increment=step))
        spin.set_numeric(True)
        grid.attach(spin, 1, row, 1, 1)
        return spin

    @staticmethod
    def _prompt_textview(default_text):
        tv = Gtk.TextView()
        tv.set_wrap_mode(Gtk.WrapMode.WORD)
        tv.get_buffer().set_text(default_text)
        return tv

    @staticmethod
    def _wrap_scroll(widget, height_px):
        sw = Gtk.ScrolledWindow()
        sw.set_size_request(-1, height_px)
        sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        sw.add(widget)
        return sw

    # ------------------------------------------------------------------
    # Server connection
    # ------------------------------------------------------------------
    def _check_server_connection(self):
        comfy_url = self.url_entry.get_text().strip('/')
        if not comfy_url:
            return False
        try:
            req = urllib.request.Request(f"{comfy_url}/system_stats")
            with urllib.request.urlopen(req, timeout=3) as res:
                return res.getcode() == 200
        except Exception as e:
            logging.debug(f"Server connection check failed: {e}")
            return False

    def on_connect_server(self, button=None):
        self.connect_btn.set_sensitive(False)
        self.connect_btn.set_label("Connecting...")
        self._set_status("Checking server connection...")
        threading.Thread(target=self._check_server_worker, daemon=True).start()

    def _check_server_worker(self):
        is_connected = self._check_server_connection()
        GLib.idle_add(self._update_connection_status, is_connected)

    def _update_connection_status(self, is_connected):
        if is_connected:
            self.conn_status_label.set_markup("<span color='green'>● Connected</span>")
            self.generate_btn.set_sensitive(True)
            self.connect_btn.set_label("Reconnect")
            self._set_status("Server connected.")
            self.on_refresh_models()
        else:
            self.conn_status_label.set_markup("<span color='red'>● Disconnected</span>")
            self.generate_btn.set_sensitive(False)
            self.connect_btn.set_label("Connect")
            self._set_status("Server disconnected. Check URL and ensure ComfyUI is running.")
            self.connect_btn.set_sensitive(True)
        return False

    # ------------------------------------------------------------------
    # Model refresh
    # ------------------------------------------------------------------
    def on_refresh_models(self, *args):
        self._set_status("Refreshing models…")
        for w in (
            self.model_combo, self.diffusion_model_combo, self.vae_combo,
            self.clip_combo, self.clip2_combo, self.lora_combo,
        ):
            w.set_sensitive(False)
        threading.Thread(target=self._refresh_models_worker, daemon=True).start()

    def _refresh_models_worker(self):
        comfy_url = self.url_entry.get_text().strip('/')

        def fetch(class_type, key):
            try:
                with urllib.request.urlopen(
                    f"{comfy_url}/object_info/{class_type}", timeout=5
                ) as r:
                    data = json.loads(r.read().decode('utf-8'))
                    return data[class_type]["input"]["required"][key][0]
            except Exception as e:
                logging.error(f"Fetch {class_type}.{key} failed: {e}")
                return []

        ckpts = fetch("CheckpointLoaderSimple", "ckpt_name") or [
            "v1-5-pruned-emaonly.safetensors"
        ]
        diffusion_models = fetch("UNETLoader", "unet_name") or []
        if not diffusion_models:
            diffusion_models = fetch("DiffusionModelLoader", "model_name") or []
        vaes = ["None (use checkpoint VAE)"] + fetch("VAELoader", "vae_name")
        clips_raw = fetch("DualCLIPLoader", "clip_name1")
        clips = ["(default)"] + clips_raw
        loras = ["(none)"] + fetch("LoraLoader", "lora_name")

        GLib.idle_add(
            self._apply_refreshed_models,
            ckpts, diffusion_models, vaes, clips, clips_raw, loras,
        )

    def _apply_refreshed_models(self, ckpts, diffusion_models, vaes, clips, clips_raw, loras):
        self._repopulate(self.model_combo, ckpts)
        self._repopulate(self.diffusion_model_combo, diffusion_models)
        self._repopulate(self.vae_combo, vaes)
        self._repopulate(self.clip_combo, clips)
        self._repopulate(
            self.clip2_combo,
            clips_raw if clips_raw else ["(no models found)"],
        )
        self._repopulate(self.lora_combo, loras)
        for w in (
            self.model_combo, self.diffusion_model_combo, self.vae_combo,
            self.clip_combo, self.clip2_combo, self.lora_combo,
        ):
            w.set_sensitive(True)
        self._set_status("Models loaded.")
        return False

    @staticmethod
    def _repopulate(combo, items):
        combo.remove_all()
        for it in items:
            combo.append(it, it)
        if items:
            combo.set_active(0)

    def _set_status(self, text):
        GLib.idle_add(self.status_label.set_text, text)

    # ------------------------------------------------------------------
    # Generate execution
    # ------------------------------------------------------------------
    def on_generate(self, button):
        try:
            self._sync_canvas_dimensions()
            self._do_generate()
        except Exception as e:
            logging.exception("on_generate crashed")
            self._set_status(f"Error: {e}")
            GLib.idle_add(self._reset_generate_button, False, str(e))

    def _do_generate(self):
        image, drawable = _get_active_image_and_drawable()
        if image is None and self._initial_image is not None:
            image = self._initial_image
            drawable = self._initial_drawables[0] if self._initial_drawables else None
        if image is None:
            raise RuntimeError("No open image in GIMP. Open or create an image first.")
        if drawable is None:
            raise RuntimeError("No active layer found. Select a layer and try again.")
        drawables = [drawable]
        logging.debug(f"Resolved image={image.get_name()}, drawable={drawable.get_name()}")
        GLib.idle_add(self._set_generate_button_busy, True)
        self._set_status("Generating…")
        t = threading.Thread(target=self._generate_worker, args=(image, drawables), daemon=True)
        t.start()

    def _set_generate_button_busy(self, busy):
        self.generate_btn.set_sensitive(not busy)
        self.generate_btn.set_label("⏳ Generating…" if busy else "🚀 Generate / Apply Style")
        return False

    def _reset_generate_button(self, success, error=""):
        self.generate_btn.set_sensitive(True)
        if success:
            self.generate_btn.set_label("🚀 Generate / Apply Style")
            self._set_status("Done.")
        else:
            short = (error or "unknown error")[:40]
            self.generate_btn.set_label(f"❌ Failed: {short}")
            self._set_status(f"Failed: {error}")
            GLib.timeout_add(3500, self._restore_button_label)
        return False

    def _restore_button_label(self):
        self.generate_btn.set_label("🚀 Generate / Apply Style")
        return False

    # ------------------------------------------------------------------
    # Worker thread
    # ------------------------------------------------------------------
    def _generate_worker(self, image, drawables):
        try:
            self._run_generation(image, drawables)
        except Exception as e:
            logging.exception("Generation failed")
            GLib.idle_add(self._reset_generate_button, False, str(e))

    def _collect_params(self):
        buf = self.prompt_view.get_buffer()
        prompt = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
        nbuf = self.neg_prompt_view.get_buffer()
        neg = nbuf.get_text(nbuf.get_start_iter(), nbuf.get_end_iter(), True)

        import random
        seed_text = self.seed_entry.get_text().strip()
        if self.random_seed_chk.get_active() or seed_text in ("", "-1"):
            seed = random.randint(1, 2**48 - 1)
        else:
            try:
                seed = int(seed_text)
            except ValueError:
                seed = random.randint(1, 2**48 - 1)

        vae_name = self.vae_combo.get_active_text() or ""
        if vae_name.startswith("None"):
            vae_name = ""

        clip_name = self.clip_combo.get_active_text() or ""
        if clip_name.startswith("(default)"):
            clip_name = ""

        clip2_name = ""
        if self.use_second_clip_chk.get_active():
            clip2_name = self.clip2_combo.get_active_text() or ""
            if clip2_name.startswith("(default)") or clip2_name.startswith("(no "):
                clip2_name = ""

        clip_type = self.clip_type_combo.get_active_id() or "sdxl"

        lora_name = self.lora_combo.get_active_text() or ""
        if lora_name.startswith("(none)"):
            lora_name = ""

        model_type = self.model_type_combo.get_active_id()
        if model_type == "checkpoint":
            model_name = self.model_combo.get_active_text()
        else:
            model_name = self.diffusion_model_combo.get_active_text()

        return {
            "comfy_url":       self.url_entry.get_text().strip('/'),
            "mode":            self.mode_combo.get_active_id(),
            "model_type":      model_type,
            "model":           model_name,
            "vae":             vae_name,
            "clip":            clip_name,
            "use_second_clip": self.use_second_clip_chk.get_active(),
            "clip2":           clip2_name,
            "clip_type":       clip_type,
            "lora":            lora_name,
            "lora_model":      round(self.lora_model_adj.get_value(), 3),
            "lora_clip":       round(self.lora_clip_adj.get_value(), 3),
            "prompt":          prompt,
            "neg_prompt":      neg,
            "steps":           int(self.steps_adj.get_value()),
            "cfg":             float(self.cfg_adj.get_value()),
            "denoise":         float(self.denoise_adj.get_value()),
            "sampler":         self.sampler_combo.get_active_text(),
            "scheduler":       self.scheduler_combo.get_active_text(),
            "width":           int(self.width_spin.get_value()),
            "height":          int(self.height_spin.get_value()),
            "batch":           int(self.batch_spin.get_value()),
            "seed":            seed,
        }

    # ------------------------------------------------------------------
    # ComfyUI workflow builder
    # ------------------------------------------------------------------
    def _build_workflow(self, p, server_filename="", server_subfolder=""):
        wf = {}

        # ---- Auto-detect Flux 2 Klein from filename if frontend misses it ----
        model_name_lower = p["model"].lower()
        if "flux" in model_name_lower and ("klein" in model_name_lower or "2" in model_name_lower):
            p["model_type"] = "flux2_klein"

        # ---- Model loading ----
        if p["model_type"] in ["diffusion", "flux2_klein"]:
            wf["10"] = {
                "class_type": "UNETLoader",
                "inputs": {"unet_name": p["model"], "weight_dtype": "default"},
            }
            model_out = ["10", 0]
            clip_out = None
            vae_out = None
        else:
            wf["10"] = {
                "class_type": "CheckpointLoaderSimple",
                "inputs": {"ckpt_name": p["model"]},
            }
            model_out = ["10", 0]
            clip_out = ["10", 1]
            vae_out = ["10", 2]

        # ---- VAE ----
        if p["vae"]:
            wf["11"] = {"class_type": "VAELoader", "inputs": {"vae_name": p["vae"]}}
            vae_out = ["11", 0]

        if vae_out is None:
            raise RuntimeError(
                "VAE is required for diffusion models. "
                "Please select a VAE in the Models tab."
            )

        # ---- CLIP / DualCLIPLoader ----
        use_dual_clip = (p["model_type"] in ["diffusion", "flux2_klein"]) or bool(p["clip"])
        if use_dual_clip:
            if not p["clip"]:
                raise RuntimeError(
                    "CLIP model is required for diffusion models. "
                    "Please select a CLIP model in the Models tab."
                )

            # GIMP AI verification bypass / soft match for Flux 2 text encoders
            clip_name_lower = p["clip"].lower()
            if p["model_type"] == "flux2_klein" and "qwen" not in clip_name_lower:
                # If your UI code runs a strict text-match elsewhere, this handles the fall-through
                pass

            clip_name2 = (
                p["clip2"]
                if p["use_second_clip"] and p["clip2"]
                else p["clip"]
            )
            wf["12"] = {
                "class_type": "DualCLIPLoader",
                "inputs": {
                    "clip_name1": p["clip"],
                    "clip_name2": clip_name2,
                    "type": p["clip_type"],
                },
            }
            clip_out = ["12", 0]



    def _build_workflow1(self, p, server_filename="", server_subfolder=""):
        wf = {}

        # ---- Model loading ----
        if p["model_type"] == "diffusion":
            wf["10"] = {
                "class_type": "UNETLoader",
                "inputs": {"unet_name": p["model"], "weight_dtype": "default"},
            }
            model_out = ["10", 0]
            clip_out = None
            vae_out = None
        else:
            wf["10"] = {
                "class_type": "CheckpointLoaderSimple",
                "inputs": {"ckpt_name": p["model"]},
            }
            model_out = ["10", 0]
            clip_out = ["10", 1]
            vae_out = ["10", 2]

        # ---- VAE ----
        if p["vae"]:
            wf["11"] = {"class_type": "VAELoader", "inputs": {"vae_name": p["vae"]}}
            vae_out = ["11", 0]

        if vae_out is None:
            raise RuntimeError(
                "VAE is required for diffusion models. "
                "Please select a VAE in the Models tab."
            )

        # ---- CLIP / DualCLIPLoader ----
        use_dual_clip = (p["model_type"] == "diffusion") or bool(p["clip"])
        if use_dual_clip:
            if not p["clip"]:
                raise RuntimeError(
                    "CLIP model is required for diffusion models. "
                    "Please select a CLIP model in the Models tab.\n\n"
                    "For Flux models you need clip_l.safetensors and/or "
                    "t5xxl_fp16.safetensors — NOT language models like Qwen or LLaMA."
                )
            clip_name2 = (
                p["clip2"]
                if p["use_second_clip"] and p["clip2"]
                else p["clip"]
            )
            wf["12"] = {
                "class_type": "DualCLIPLoader",
                "inputs": {
                    "clip_name1": p["clip"],
                    "clip_name2": clip_name2,
                    "type": p["clip_type"],
                },
            }
            clip_out = ["12", 0]

        # ---- LoRA ----
        if p["lora"]:
            wf["13"] = {
                "class_type": "LoraLoader",
                "inputs": {
                    "lora_name": p["lora"],
                    "strength_model": p["lora_model"],
                    "strength_clip": p["lora_clip"],
                    "model": model_out,
                    "clip": clip_out,
                },
            }
            model_out = ["13", 0]
            clip_out = ["13", 1]

        # ---- Text encoding ----
        wf["20"] = {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": p["prompt"], "clip": clip_out},
        }
        wf["21"] = {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": p["neg_prompt"], "clip": clip_out},
        }

        # ---- Latent / source image ----
        if p["mode"] == "img2img" and server_filename:
            full_image_path = server_filename
            if server_subfolder:
                full_image_path = f"{server_subfolder}/{server_filename}"
            wf["30"] = {"class_type": "LoadImage", "inputs": {"image": full_image_path}}
            wf["31"] = {
                "class_type": "VAEEncode",
                "inputs": {"pixels": ["30", 0], "vae": vae_out},
            }
            latent_in = ["31", 0]
            denoise = p["denoise"]
        else:
            wf["30"] = {
                "class_type": "EmptyLatentImage",
                "inputs": {
                    "width": p["width"],
                    "height": p["height"],
                    "batch_size": p["batch"],
                },
            }
            latent_in = ["30", 0]
            denoise = 1.0

        # ---- Sampling ----
        wf["40"] = {
            "class_type": "KSampler",
            "inputs": {
                "seed": p["seed"],
                "steps": p["steps"],
                "cfg": p["cfg"],
                "sampler_name": p["sampler"],
                "scheduler": p["scheduler"],
                "denoise": denoise,
                "model": model_out,
                "positive": ["20", 0],
                "negative": ["21", 0],
                "latent_image": latent_in,
            },
        }

        # ---- Decode & save ----
        wf["50"] = {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["40", 0], "vae": vae_out},
        }
        wf["60"] = {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": "GIMP_Docker", "images": ["50", 0]},
        }
        return wf

    # ------------------------------------------------------------------
    # Image upload to ComfyUI
    # ------------------------------------------------------------------
    def _upload_image_to_comfy(self, comfy_url, local_path):
        boundary = '----GimpAiDockerBoundary'
        with open(local_path, 'rb') as f:
            file_bytes = f.read()
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="image"; filename="gimp_input.png"\r\n'
            f"Content-Type: image/png\r\n"
            f"\r\n"
        ).encode('utf-8') + file_bytes + f"\r\n--{boundary}--\r\n".encode('utf-8')
        req = urllib.request.Request(
            f"{comfy_url}/upload/image",
            data=body,
            headers={'Content-Type': f'multipart/form-data; boundary={boundary}'},
        )
        with urllib.request.urlopen(req, timeout=30) as res:
            resp_data = json.loads(res.read().decode('utf-8'))
            return resp_data.get("name", ""), resp_data.get("subfolder", "")

    # ------------------------------------------------------------------
    # Full generation pipeline
    # ------------------------------------------------------------------
    def _run_generation(self, image, drawables):
        p = self._collect_params()
        logging.debug(f"Params: {p}")

        server_filename = ""
        server_subfolder = ""
        temp_path = os.path.join(tempfile.gettempdir(), "gimp_transfer.png")

        if p["mode"] == "img2img":
            self._set_status("Exporting layer…")
            self._export_layer_to_png(drawables[0], temp_path)
            if not os.path.exists(temp_path):
                raise RuntimeError("Failed to export layer to PNG.")
            self._set_status("Uploading to ComfyUI…")
            server_filename, server_subfolder = self._upload_image_to_comfy(
                p["comfy_url"], temp_path
            )
            logging.debug(
                f"Uploaded: filename={server_filename}, subfolder={server_subfolder}"
            )
            try:
                os.remove(temp_path)
            except OSError:
                pass
            if not server_filename:
                raise RuntimeError("ComfyUI did not return an uploaded filename.")
            workflow = self._build_workflow(p, server_filename, server_subfolder)
        else:
            workflow = self._build_workflow(p)

        payload = json.dumps(
            {"client_id": "gimp_docker", "prompt": workflow}
        ).encode('utf-8')
        req = urllib.request.Request(
            f"{p['comfy_url']}/prompt",
            data=payload,
            headers={'Content-Type': 'application/json'},
        )
        self._set_status("Queued on ComfyUI…")
        with urllib.request.urlopen(req, timeout=15) as res:
            prompt_id = json.loads(res.read().decode('utf-8')).get("prompt_id")

        if not prompt_id:
            raise RuntimeError("No prompt_id returned from ComfyUI.")

        max_wait = 180
        for _ in range(max_wait):
            time.sleep(1)
            try:
                with urllib.request.urlopen(
                    f"{p['comfy_url']}/history/{prompt_id}", timeout=3
                ) as r:
                    hist = json.loads(r.read().decode('utf-8'))
            except Exception:
                continue
            if prompt_id not in hist:
                continue
            entry = hist[prompt_id]
            status = entry.get("status", {})
            if status.get("status_str") == "error":
                # Parse ComfyUI error for better messaging
                exc_msg = ""
                msgs = status.get("messages", [])
                for m in msgs:
                    if m[0] == "execution_error":
                        exc_msg = m[1].get("exception_message", "")
                        break
                if exc_msg and "cannot be multiplied" in exc_msg:
                    raise RuntimeError(
                        f"CLIP model mismatch! The CLIP file you selected is incompatible "
                        f"with the diffusion model.\n\n"
                        f"ComfyUI detail: {exc_msg}\n\n"
                        f"→ For Flux models, use clip_l.safetensors and/or t5xxl_fp16.safetensors.\n"
                        f"→ Make sure 'CLIP Type' matches your model (Flux → 'flux').\n"
                        f"→ Do NOT use language models (Qwen, LLaMA, etc.) as CLIP."
                    )
                raise RuntimeError(f"ComfyUI error: {status}")
            outputs = entry.get("outputs", {})
            if "60" in outputs:
                imgs = outputs["60"].get("images", [])
                if imgs:
                    info = imgs[0]
                    view_url = (
                        f"{p['comfy_url']}/view?"
                        f"filename={urllib.parse.quote(info['filename'])}"
                        f"&subfolder={urllib.parse.quote(info.get('subfolder', ''))}"
                        f"&type={urllib.parse.quote(info.get('type', 'output'))}"
                    )
                    self._set_status("Downloading result…")
                    with urllib.request.urlopen(view_url, timeout=30) as r:
                        img_bytes = r.read()
                    out_path = os.path.join(tempfile.gettempdir(), "comfy_output.png")
                    with open(out_path, 'wb') as f:
                        f.write(img_bytes)
                    self._set_status("Download complete. Loading into GIMP…")
                    GLib.idle_add(self._load_generated_image, image, out_path, p["mode"])
                    return
        raise RuntimeError("Timeout waiting for ComfyUI generation.")

    # ==================================================================
    # PNG EXPORT — Multi-method fallback for GIMP 3.x compatibility
    # ==================================================================
    def _export_layer_to_png(self, layer, out_path):
        """Export a layer to PNG trying four methods in order."""
        # Clean up
        if os.path.exists(out_path):
            try:
                os.remove(out_path)
            except OSError:
                pass

        temp_img = Gimp.Image.new(
            layer.get_width(), layer.get_height(), Gimp.ImageBaseType.RGB
        )
        temp_layer = layer.copy()
        temp_img.insert_layer(temp_layer, None, 0)
        temp_img.set_selected_layers([temp_layer])

        file = Gio.File.new_for_path(out_path)
        success = False
        last_error = ""

        # ---- Method 1: Gimp.file_save ----
        try:
            logging.debug("PNG export: trying Gimp.file_save")
            result = Gimp.file_save(Gimp.RunMode.NONINTERACTIVE, temp_img, file)
            if result and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                logging.debug("PNG export: Gimp.file_save succeeded")
                success = True
            else:
                last_error = "file_save returned False or file not created"
                logging.debug(f"PNG export: file_save issue — {last_error}")
        except Exception as e:
            last_error = str(e)
            logging.debug(f"PNG export: Gimp.file_save failed — {e}")

        # ---- Method 2: PDB file-png-export (safe result handling) ----
        if not success:
            try:
                logging.debug("PNG export: trying PDB file-png-export")
                pdb = Gimp.get_pdb()
                proc = pdb.lookup_procedure('file-png-export')
                if proc:
                    cfg = proc.create_config()
                    cfg.set_property('run-mode', Gimp.RunMode.NONINTERACTIVE)
                    cfg.set_property('image', temp_img)
                    cfg.set_property('file', file)

                    # Discover valid properties
                    valid_props = []
                    try:
                        valid_props = [p.name for p in proc.list_arguments()]
                        logging.debug(f"PNG export: file-png-export props = {valid_props}")
                    except Exception as e:
                        logging.debug(f"PNG export: could not list props — {e}")

                    # Set drawables (critical for GIMP 3.x)
                    if 'drawables' in valid_props:
                        set_ok = False
                        for setter in (
                            lambda: cfg.set_property(
                                'drawables',
                                Gimp.ObjectArray.new(Gimp.Drawable, [temp_layer], False),
                            ),
                            lambda: cfg.set_property('drawables', [temp_layer]),
                        ):
                            try:
                                setter()
                                set_ok = True
                                break
                            except Exception as e:
                                logging.debug(f"PNG export: drawables setter failed — {e}")
                        if not set_ok:
                            logging.warning("PNG export: could not set drawables at all")

                    # Set optional PNG params
                    for name, val in [
                        ('interlaced', False),
                        ('interlace', False),
                        ('compression', 9),
                        ('save-transparent-pixels', True),
                        ('save-transparent', True),
                    ]:
                        if name in valid_props:
                            try:
                                cfg.set_property(name, val)
                            except Exception:
                                pass

                    result = proc.run(cfg)

                    # Safely inspect result — handle empty GimpValueArray
                    try:
                        n = result.length()
                        logging.debug(f"PNG export: PDB result length = {n}")
                        if n > 0:
                            status_val = result.index(0)
                            if status_val == Gimp.PDBStatusType.SUCCESS:
                                if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                                    logging.debug("PNG export: PDB succeeded")
                                    success = True
                                else:
                                    last_error = "PDB reported success but file is missing/empty"
                            else:
                                last_error = f"PDB returned non-success status: {status_val}"
                        else:
                            last_error = "PDB returned empty result (GimpValueArray has 0 elements)"
                            logging.debug(f"PNG export: {last_error}")
                    except Exception as e:
                        last_error = f"Error reading PDB result: {e}"
                        logging.debug(f"PNG export: {last_error}")
                    # Even if result parsing failed, check if file was created
                    if not success and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                        logging.debug("PNG export: file exists despite result parsing error")
                        success = True
                else:
                    last_error = "file-png-export procedure not found in PDB"
            except Exception as e:
                last_error = str(e)
                logging.debug(f"PNG export: PDB method failed — {e}")

        # ---- Method 3: Raw pixel extraction → manual PNG write ----
        if not success:
            try:
                logging.debug("PNG export: trying raw pixel extraction")
                self._write_png_from_buffer(temp_layer, out_path)
                if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                    logging.debug("PNG export: raw pixel method succeeded")
                    success = True
                else:
                    last_error = "Raw pixel write produced no file"
            except Exception as e:
                last_error = str(e)
                logging.debug(f"PNG export: raw pixel method failed — {e}")

        # ---- Method 4: GEGL png-save node ----
        if not success:
            try:
                logging.debug("PNG export: trying GEGL png-save node")
                self._export_via_gegl_node(temp_layer, out_path)
                if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                    logging.debug("PNG export: GEGL node method succeeded")
                    success = True
                else:
                    last_error = "GEGL node produced no file"
            except Exception as e:
                last_error = str(e)
                logging.debug(f"PNG export: GEGL node method failed — {e}")

        # ---- Cleanup ----
        temp_img.delete()

        if not success:
            raise RuntimeError(
                f"All PNG export methods failed.\n"
                f"Last error: {last_error}\n\n"
                f"Check {log_file} for detailed debug info."
            )

    def _write_png_from_buffer(self, layer, out_path):
        """Extract raw pixels from a GEGL buffer and write a PNG using stdlib only."""
        width = layer.get_width()
        height = layer.get_height()
        buf = layer.get_buffer()
        rect = Gegl.Rectangle.new(0, 0, width, height)

        # Get raw bytes from GEGL buffer
        gbytes = buf.get_pixel_data(rect)
        raw = gbytes.get_data()

        total_pixels = width * height
        bpp = len(raw) // total_pixels if total_pixels > 0 else 0
        logging.debug(
            f"Raw pixel extraction: {len(raw)} bytes, "
            f"{width}x{height} = {total_pixels} px, {bpp} B/px"
        )

        if bpp == 4:
            # 8-bit RGBA — use directly
            rgba = bytes(raw)
        elif bpp == 3:
            # 8-bit RGB — add opaque alpha
            rgba = bytearray()
            for i in range(0, len(raw), 3):
                rgba.extend(raw[i:i + 3])
                rgba.append(255)
            rgba = bytes(rgba)
        elif bpp == 8:
            # 16-bit RGBA (big-endian uint16 per channel) → downsample to 8-bit
            rgba = bytearray()
            for i in range(0, len(raw), 8):
                r = struct.unpack('>H', raw[i:i + 2])[0] >> 8
                g = struct.unpack('>H', raw[i + 2:i + 4])[0] >> 8
                b = struct.unpack('>H', raw[i + 4:i + 6])[0] >> 8
                a = struct.unpack('>H', raw[i + 6:i + 8])[0] >> 8
                rgba.extend((r, g, b, a))
            rgba = bytes(rgba)
        elif bpp == 6:
            # 16-bit RGB → add alpha
            rgba = bytearray()
            for i in range(0, len(raw), 6):
                r = struct.unpack('>H', raw[i:i + 2])[0] >> 8
                g = struct.unpack('>H', raw[i + 2:i + 4])[0] >> 8
                b = struct.unpack('>H', raw[i + 4:i + 6])[0] >> 8
                rgba.extend((r, g, b, 255))
            rgba = bytes(rgba)
        elif bpp == 16:
            # 32-bit float RGBA → convert to 8-bit
            import array as arr_mod
            rgba = bytearray()
            for i in range(0, len(raw), 16):
                vals = struct.unpack('>ffff', raw[i:i + 16])
                for v in vals[:3]:
                    rgba.append(max(0, min(255, int(v * 255))))
                rgba.append(max(0, min(255, int(vals[3] * 255))))
            rgba = bytes(rgba)
        elif bpp == 12:
            # 32-bit float RGB → add alpha
            rgba = bytearray()
            for i in range(0, len(raw), 12):
                vals = struct.unpack('>fff', raw[i:i + 12])
                for v in vals:
                    rgba.append(max(0, min(255, int(v * 255))))
                rgba.append(255)
            rgba = bytes(rgba)
        else:
            raise RuntimeError(
                f"Unsupported pixel format: {bpp} bytes per pixel. "
                f"Cannot convert to PNG."
            )

        _write_raw_png(out_path, width, height, rgba)

    def _export_via_gegl_node(self, layer, out_path):
        """Try saving via a GEGL png-save processing node."""
        buf = layer.get_buffer()

        # Try multiple GEGL node creation patterns
        for create_fn in (
            # Pattern A: Gegl.Node() constructor
            lambda: self._gegl_save_pattern_a(buf, out_path),
            # Pattern B: Gegl.Node.new() with operation name
            lambda: self._gegl_save_pattern_b(buf, out_path),
        ):
            try:
                create_fn()
                if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                    return
            except Exception as e:
                logging.debug(f"GEGL pattern failed: {e}")
                continue
        raise RuntimeError("All GEGL node patterns failed")

    def _gegl_save_pattern_a(self, buf, out_path):
        """GEGL save using Gegl.Node() + set_property."""
        source = Gegl.Node()
        source.set_property('operation', 'gegl:buffer-source')
        source.set_property('buffer', buf)

        sink = Gegl.Node()
        sink.set_property('operation', 'gegl:png-save')
        sink.set_property('path', out_path)

        source.connect('output', sink, 'input')
        sink.process()

    def _gegl_save_pattern_b(self, buf, out_path):
        """GEGL save using Gegl.Node.new(operation)."""
        source = Gegl.Node.new('gegl:buffer-source')
        source.set_property('buffer', buf)

        sink = Gegl.Node.new('gegl:png-save')
        sink.set_property('path', out_path)

        source.connect_to('output', sink, 'input')
        sink.process()

    # ------------------------------------------------------------------
    # Load generated image into GIMP
    # ------------------------------------------------------------------
    def _load_generated_image(self, original_image, temp_out_path, mode):
        """Load the generated PNG and insert it as a new layer."""
        if temp_out_path in self._processed_files:
            logging.debug(f"Skipping duplicate call for: {temp_out_path}")
            return False
        self._processed_files.add(temp_out_path)
        temp_loaded_img = None
        try:
            logging.debug("=== _load_generated_image START ===")
            if not os.path.exists(temp_out_path):
                msg = f"Generated file missing: {temp_out_path}"
                Gimp.message(msg)
                self._set_status(msg)
                GLib.idle_add(self._reset_generate_button, False, "Missing output")
                return False

            if os.path.getsize(temp_out_path) == 0:
                Gimp.message("Generated file is empty (0 bytes).")
                self._set_status("Error: output file is empty")
                GLib.idle_add(self._reset_generate_button, False, "Empty file")
                return False

            gio_file = Gio.File.new_for_path(temp_out_path)
            try:
                temp_loaded_img = Gimp.file_load(Gimp.RunMode.NONINTERACTIVE, gio_file)
            except Exception as e:
                logging.warning(f"Gimp.file_load failed: {e}")

            if temp_loaded_img is None:
                pdb = Gimp.get_pdb()
                proc = pdb.lookup_procedure('file-png-load')
                if proc:
                    cfg = proc.create_config()
                    cfg.set_property('run-mode', Gimp.RunMode.NONINTERACTIVE)
                    cfg.set_property('file', gio_file)
                    result = proc.run(cfg)
                    try:
                        if result.length() > 0 and result.index(0) == Gimp.PDBStatusType.SUCCESS:
                            if result.length() > 1:
                                temp_loaded_img = result.index(1)
                    except Exception as e:
                        logging.debug(f"Error parsing file-png-load result: {e}")

            if temp_loaded_img is None:
                Gimp.message("GIMP failed to parse the image data.")
                self._set_status("Error: could not load image")
                GLib.idle_add(self._reset_generate_button, False, "File parsing failed")
                return False

            layers = temp_loaded_img.get_layers()
            if not layers:
                Gimp.message("Loaded image contains no layers.")
                GLib.idle_add(self._reset_generate_button, False, "No layers in output")
                return False

            source_layer = layers[0]
            target_image = original_image

            import time as _time
            timestamp = _time.strftime("%H%M%S")
            width = source_layer.get_width()
            height = source_layer.get_height()

            try:
                layer_type = source_layer.get_image_type()
            except Exception:
                layer_type = Gimp.ImageBaseType.RGB

            new_layer = Gimp.Layer.new(
                target_image,
                f"GimpAI {mode} {timestamp}",
                width,
                height,
                layer_type,
                100.0,
                Gimp.LayerMode.NORMAL,
            )

            target_image.insert_layer(new_layer, None, 0)

            try:
                src_buffer = source_layer.get_buffer()
                dst_buffer = new_layer.get_buffer()
                rect = Gegl.Rectangle.new(0, 0, width, height)
                src_buffer.copy(rect, Gegl.AbyssPolicy.NONE, dst_buffer, rect)
                dst_buffer.flush()
                new_layer.update(0, 0, width, height)
                logging.debug(f"Copied {width}x{height} pixels via src_buffer.copy()")
            except Exception as e:
                logging.error(f"Buffer copy failed: {e}")
                Gimp.message(f"Warning: Could not copy pixels to new layer: {e}")
                return False

            new_layer.set_visible(True)
            new_layer.set_opacity(100.0)
            new_layer.set_mode(Gimp.LayerMode.NORMAL)

            try:
                Gimp.displays_flush()
            except Exception:
                pass

            self._set_status(f"✓ Added layer: {new_layer.get_name()}")
            GLib.idle_add(self._reset_generate_button, True)
            return False

        except Exception as e:
            import traceback
            logging.error(f"Critical error: {traceback.format_exc()}")
            Gimp.message(f"Critical error loading image: {str(e)}")
            self._set_status(f"Error loading image: {e}")
            GLib.idle_add(self._reset_generate_button, False, str(e))
            return False
        finally:
            try:
                if os.path.exists(temp_out_path):
                    os.remove(temp_out_path)
            except OSError:
                pass
            try:
                if temp_loaded_img is not None:
                    temp_loaded_img.delete()
            except Exception:
                pass
            try:
                GLib.timeout_add(
                    1000, lambda: self._processed_files.discard(temp_out_path) or False
                )
            except Exception:
                pass


# --- GIMP 3 Plugin Initialization ---
Gimp.main(GimpAiDockablePlugin.__gtype__, sys.argv)
