#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import sys
import os
import json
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
logging.basicConfig(filename=log_file, level=logging.DEBUG,
                    format='%(asctime)s - %(levelname)s - %(message)s')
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

temp_out_path = '/tmp/'

# ---------------------------------------------------------------------------
# Robust image/drawable resolver for GIMP 3.2
# ---------------------------------------------------------------------------
def _get_active_image_and_drawable():
    """Fetch the currently active image + drawable in GIMP 3.2."""
    image = None
    drawable = None
    try:
        images = Gimp.image_list()
        if images:
            image = images[0]
    except Exception as e:
        logging.debug(f"Gimp.image_list() failed: {e}")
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
            except Exception as e:
                logging.debug(f"{attr} failed: {e}")
    if drawable is None:
        try:
            drawable = image.get_active_layer()
        except Exception as e:
            logging.debug(f"get_active_layer failed: {e}")
    return image, drawable

class GimpAiDockablePlugin(Gimp.PlugIn):
    def do_query_procedures(self):
        logging.debug("do_query_procedures called")
        return ['gimpai-docker-panel']

    def do_create_procedure(self, name):
        logging.debug(f"do_create_procedure called for: {name}")
        if name == 'gimpai-docker-panel':
            procedure = Gimp.ImageProcedure.new(
                self, name, Gimp.PDBProcType.PLUGIN, self.run_docker, None
            )
            procedure.set_documentation(
                "GimpAI Diffusion Panel",
                "Persistent dockable docker UI panel to control ComfyUI.",
                name
            )
            procedure.set_menu_label("GimpAI Control Panel")
            procedure.set_image_types("*")
            procedure.add_menu_path("<Image>/Extensions/")
            return procedure
        return None

    def run_docker(self, procedure, run_mode, image, drawables, args, run_data):
        logging.debug(f"run_docker called! run_mode: {run_mode}")
        if run_mode != Gimp.RunMode.INTERACTIVE:
            return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, None)
        self._initial_image = image
        self._initial_drawables = list(drawables) if drawables else []
        try:
            GimpUi.init("gimpai-docker-panel")
            logging.debug("GimpUi initialized successfully")
        except Exception as e:
            logging.error(f"Failed to init GimpUi: {e}")
            return procedure.new_return_values(Gimp.PDBStatusType.EXECUTION_ERROR, GLib.Error())

        # --- Create Dockable Dialog ---
        window = GimpUi.Dialog(use_header_bar=True)
        window.set_title("GimpAI Diffusion")
        window.set_default_size(380, 650)
        window.connect("response", lambda d, r: Gtk.main_quit())
        content_area = window.get_content_area()

        # --- Notebook for Clutter-Free Tabs ---
        notebook = Gtk.Notebook()
        notebook.set_scrollable(True)
        content_area.pack_start(notebook, True, True, 0)

        # ================= TAB 1: GENERATE =================
        page1 = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        page1.set_border_width(10)

        mode_hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        mode_hbox.pack_start(Gtk.Label(label="Mode:"), False, False, 0)
        self.mode_combo = Gtk.ComboBoxText()
        self.mode_combo.append("txt2img", "Text → Image (new layer)")
        self.mode_combo.append("img2img", "Image → Image (edit active)")
        self.mode_combo.set_active(0)
        mode_hbox.pack_start(self.mode_combo, True, True, 0)
        page1.pack_start(mode_hbox, False, False, 0)

        page1.pack_start(Gtk.Label(label="Positive Prompt", xalign=0.0), False, False, 0)
        self.prompt_view = self._prompt_textview("a high-tech cybernetic workspace, hyperrealistic, 8k resolution")
        page1.pack_start(self._wrap_scroll(self.prompt_view, 100), True, True, 0)

        page1.pack_start(Gtk.Label(label="Negative Prompt", xalign=0.0), False, False, 0)
        self.neg_prompt_view = self._prompt_textview("blurry, low quality, distorted, watermark, text")
        page1.pack_start(self._wrap_scroll(self.neg_prompt_view, 80), True, True, 0)

        self.generate_btn = Gtk.Button(label="🚀 Generate / Apply Style")
        self.generate_btn.set_sensitive(False)  # DISABLED UNTIL SERVER CONNECTS
        self.generate_btn.set_margin_top(8)
        self.generate_btn.connect("clicked", self.on_generate)
        page1.pack_start(self.generate_btn, False, False, 0)

        self.status_label = Gtk.Label(label="Idle.")
        self.status_label.set_xalign(0.0)
        self.status_label.set_line_wrap(True)
        page1.pack_start(self.status_label, False, False, 0)

        notebook.append_page(page1, Gtk.Label(label="Generate"))

        # ================= TAB 2: MODELS =================
        page2 = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        page2.set_border_width(10)

        # Model Type Selection
        model_type_hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        model_type_hbox.pack_start(Gtk.Label(label="Model Type:"), False, False, 0)
        self.model_type_combo = Gtk.ComboBoxText()
        self.model_type_combo.append("checkpoint", "Checkpoint (SD 1.5/SDXL)")
        self.model_type_combo.append("diffusion", "Diffusion Model (Flux, etc.)")
        self.model_type_combo.set_active(0)
        self.model_type_combo.connect("changed", self.on_model_type_changed)
        model_type_hbox.pack_start(self.model_type_combo, True, True, 0)
        page2.pack_start(model_type_hbox, False, False, 0)

        grid2 = Gtk.Grid()
        grid2.set_column_spacing(8)
        grid2.set_row_spacing(6)

        # Checkpoint model selector
        self.model_combo = Gtk.ComboBoxText()
        self._add_to_grid(grid2, 0, "Checkpoint:", self.model_combo)

        # Diffusion model selector (hidden by default)
        self.diffusion_model_combo = Gtk.ComboBoxText()
        self._add_to_grid(grid2, 1, "Diffusion Model:", self.diffusion_model_combo)
        self.diffusion_model_combo.set_visible(False)
        grid2.get_child_at(0, 1).set_visible(False)  # Hide label initially

        self.vae_combo = Gtk.ComboBoxText()
        self._add_to_grid(grid2, 2, "VAE:", self.vae_combo)

        self.clip_combo = Gtk.ComboBoxText()
        self._add_to_grid(grid2, 3, "CLIP:", self.clip_combo)

        self.lora_combo = Gtk.ComboBoxText()
        self._add_to_grid(grid2, 4, "LoRA:", self.lora_combo)

        page2.pack_start(grid2, False, False, 0)

        lora_grid = Gtk.Grid()
        lora_grid.set_column_spacing(8)
        lora_grid.set_row_spacing(6)

        self.lora_model_adj = Gtk.Adjustment(value=1.0, lower=-10.0, upper=10.0, step_increment=0.05)
        lora_model_scale = Gtk.Scale(adjustment=self.lora_model_adj, orientation=Gtk.Orientation.HORIZONTAL)
        lora_model_scale.set_digits(2)
        self._add_to_grid(lora_grid, 0, "LoRA Model:", lora_model_scale)

        self.lora_clip_adj = Gtk.Adjustment(value=1.0, lower=-10.0, upper=10.0, step_increment=0.05)
        lora_clip_scale = Gtk.Scale(adjustment=self.lora_clip_adj, orientation=Gtk.Orientation.HORIZONTAL)
        lora_clip_scale.set_digits(2)
        self._add_to_grid(lora_grid, 1, "LoRA CLIP:", lora_clip_scale)

        page2.pack_start(lora_grid, False, False, 0)

        refresh_btn = Gtk.Button(label="🔄 Refresh Models from Server")
        refresh_btn.connect("clicked", lambda b: self.on_refresh_models())
        page2.pack_start(refresh_btn, False, False, 8)

        notebook.append_page(page2, Gtk.Label(label="Models"))

        # ================= TAB 3: SAMPLING =================
        page3 = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        page3.set_border_width(10)

        grid3 = Gtk.Grid()
        grid3.set_column_spacing(8)
        grid3.set_row_spacing(6)

        self.steps_adj = Gtk.Adjustment(value=25, lower=1, upper=150, step_increment=1)
        steps_scale = Gtk.Scale(adjustment=self.steps_adj, orientation=Gtk.Orientation.HORIZONTAL)
        steps_scale.set_digits(0)
        self._add_to_grid(grid3, 0, "Steps:", steps_scale)

        self.cfg_adj = Gtk.Adjustment(value=7.5, lower=1.0, upper=30.0, step_increment=0.5)
        cfg_scale = Gtk.Scale(adjustment=self.cfg_adj, orientation=Gtk.Orientation.HORIZONTAL)
        cfg_scale.set_digits(2)
        self._add_to_grid(grid3, 1, "CFG Scale:", cfg_scale)

        self.denoise_adj = Gtk.Adjustment(value=0.55, lower=0.0, upper=1.0, step_increment=0.05)
        denoise_scale = Gtk.Scale(adjustment=self.denoise_adj, orientation=Gtk.Orientation.HORIZONTAL)
        denoise_scale.set_digits(2)
        self._add_to_grid(grid3, 2, "Denoise (img2img):", denoise_scale)

        samplers = ["euler", "euler_ancestral", "heun", "dpm_2", "dpm_2_ancestral",
                    "lms", "dpmpp_2s_ancestral", "dpmpp_sde", "dpmpp_2m", "dpmpp_2m_sde",
                    "dpmpp_3m_sde", "lcm", "ddim", "uni_pc"]
        self.sampler_combo = Gtk.ComboBoxText()
        for s in samplers:
            self.sampler_combo.append(s, s)
        self.sampler_combo.set_active(0)
        self._add_to_grid(grid3, 3, "Sampler:", self.sampler_combo)

        schedulers = ["normal", "karras", "exponential", "sgm_uniform", "simple", "ddim_uniform"]
        self.scheduler_combo = Gtk.ComboBoxText()
        for s in schedulers:
            self.scheduler_combo.append(s, s)
        self.scheduler_combo.set_active(0)
        self._add_to_grid(grid3, 4, "Scheduler:", self.scheduler_combo)

        page3.pack_start(grid3, False, False, 0)

        size_grid = Gtk.Grid()
        size_grid.set_column_spacing(8)
        size_grid.set_row_spacing(6)

        self.width_spin = self._labeled_spin(size_grid, 0, "Width:", 512, 64, 8192, 64)
        self.height_spin = self._labeled_spin(size_grid, 1, "Height:", 512, 64, 8192, 64)
        self.batch_spin = self._labeled_spin(size_grid, 2, "Batch:", 1, 1, 16, 1)
        page3.pack_start(size_grid, False, False, 0)

        seed_hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        seed_hbox.pack_start(Gtk.Label(label="Seed:"), False, False, 0)
        self.seed_entry = Gtk.Entry()
        self.seed_entry.set_text("-1")
        self.seed_entry.set_width_chars(14)
        seed_hbox.pack_start(self.seed_entry, True, True, 0)
        self.random_seed_chk = Gtk.CheckButton(label="Random")
        self.random_seed_chk.set_active(True)
        seed_hbox.pack_start(self.random_seed_chk, False, False, 0)
        page3.pack_start(seed_hbox, False, False, 0)

        notebook.append_page(page3, Gtk.Label(label="Sampling"))

        # ================= TAB 4: SERVER =================
        page4 = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        page4.set_border_width(10)

        page4.pack_start(Gtk.Label(label="ComfyUI Server URL", xalign=0.0), False, False, 0)
        self.url_entry = Gtk.Entry()
        self.url_entry.set_text("http://127.0.0.1:8188")
        page4.pack_start(self.url_entry, False, False, 0)

        self.connect_btn = Gtk.Button(label="Connect")
        self.connect_btn.connect("clicked", self.on_connect_server)
        page4.pack_start(self.connect_btn, False, False, 0)

        self.conn_status_label = Gtk.Label()
        self.conn_status_label.set_xalign(0.0)
        self.conn_status_label.set_markup("<span color='gray'>● Unknown</span>")
        page4.pack_start(self.conn_status_label, False, False, 0)

        notebook.append_page(page4, Gtk.Label(label="Server"))

        window.show_all()
        logging.debug("Window shown. Starting Gtk.main().")

        # Hide diffusion model selector initially
        self.diffusion_model_combo.set_visible(False)
        grid2.get_child_at(0, 1).set_visible(False)

        # Automatically update UI size parameters based on currently open image boundaries
        self._sync_canvas_dimensions()

        # Initial connection check
        self.on_connect_server()
        Gtk.main()
        logging.debug("Gtk.main() finished.")
        return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, None)

    def on_model_type_changed(self, combo):
        """Toggle visibility of model selectors based on type."""
        model_type = combo.get_active_id()
        grid2 = combo.get_parent().get_parent()  # Navigate to the grid
        if model_type == "checkpoint":
            self.model_combo.set_visible(True)
            grid2.get_child_at(0, 0).set_visible(True)  # Show "Checkpoint:" label
            self.diffusion_model_combo.set_visible(False)
            grid2.get_child_at(0, 1).set_visible(False)  # Hide "Diffusion Model:" label
        else:
            self.model_combo.set_visible(False)
            grid2.get_child_at(0, 0).set_visible(False)  # Hide "Checkpoint:" label
            self.diffusion_model_combo.set_visible(True)
            grid2.get_child_at(0, 1).set_visible(True)  # Show "Diffusion Model:" label

    # ------------------------------------------------------------------
    # UI helpers & Setup Logic
    # ------------------------------------------------------------------
    def _sync_canvas_dimensions(self):
        """Checks currently open canvas width and height to automatically match resolution."""
        img, _ = _get_active_image_and_drawable()
        if img is None and self._initial_image is not None:
            img = self._initial_image
        if img:
            w = img.get_width()
            h = img.get_height()
            logging.debug(f"Auto-detected active canvas size boundaries: {w}x{h}")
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
    # Server Connection
    # ------------------------------------------------------------------
    def _check_server_connection(self):
        """Checks if the ComfyUI server is reachable."""
        comfy_url = self.url_entry.get_text().strip('/')
        if not comfy_url:
            return False
        try:
            req = urllib.request.Request(f"{comfy_url}/system_stats")
            with urllib.request.urlopen(req, timeout=3) as res:
                if res.getcode() == 200:
                    return True
        except Exception as e:
            logging.debug(f"Server connection check failed: {e}")
            return False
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
        for w in (self.model_combo, self.diffusion_model_combo, self.vae_combo, self.clip_combo, self.lora_combo):
            w.set_sensitive(False)
        threading.Thread(target=self._refresh_models_worker, daemon=True).start()

    def _refresh_models_worker(self):
        comfy_url = self.url_entry.get_text().strip('/')

        def fetch(class_type, key):
            try:
                with urllib.request.urlopen(f"{comfy_url}/object_info/{class_type}", timeout=2) as r:
                    data = json.loads(r.read().decode('utf-8'))
                    return data[class_type]["input"]["required"][key][0]
            except Exception as e:
                logging.error(f"Fetch {class_type}.{key} failed: {e}")
                return []

        # Fetch checkpoint models
        ckpts = fetch("CheckpointLoaderSimple", "ckpt_name") or ["v1-5-pruned-emaonly.safetensors"]

        # Fetch diffusion models (UNETLoader for Flux, etc.)
        diffusion_models = fetch("UNETLoader", "unet_name") or []
        # Also try DiffusionModelLoader as fallback
        if not diffusion_models:
            diffusion_models = fetch("DiffusionModelLoader", "model_name") or []

        # Fetch VAE, CLIP, and LoRA models
        vaes = ["None (use checkpoint VAE)"] + fetch("VAELoader", "vae_name")
        clips = ["(default)"] + fetch("DualCLIPLoader", "clip_name1")
        loras = ["(none)"] + fetch("LoraLoader", "lora_name")

        GLib.idle_add(self._apply_refreshed_models, ckpts, diffusion_models, vaes, clips, loras)

    def _apply_refreshed_models(self, ckpts, diffusion_models, vaes, clips, loras):
        self._repopulate(self.model_combo, ckpts)
        self._repopulate(self.diffusion_model_combo, diffusion_models)
        self._repopulate(self.vae_combo, vaes)
        self._repopulate(self.clip_combo, clips)
        self._repopulate(self.lora_combo, loras)

        for w in (self.model_combo, self.diffusion_model_combo, self.vae_combo, self.clip_combo, self.lora_combo):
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
    # Generate button Execution
    # ------------------------------------------------------------------
    def on_generate(self, button):
        try:
            # Sync dimensions instantly on click invocation if changes occurred to active window context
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
        self.generate_btn.set_label("⏳ Generating…" if busy else " Generate / Apply Style")
        return False

    def _reset_generate_button(self, success, error=""):
        self.generate_btn.set_sensitive(True)
        if success:
            self.generate_btn.set_label(" Generate / Apply Style")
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
    # Worker Methods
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
        lora_name = self.lora_combo.get_active_text() or ""
        if lora_name.startswith("(none)"):
            lora_name = ""

        # Get model type and appropriate model name
        model_type = self.model_type_combo.get_active_id()
        if model_type == "checkpoint":
            model_name = self.model_combo.get_active_text()
        else:
            model_name = self.diffusion_model_combo.get_active_text()

        return {
            "comfy_url": self.url_entry.get_text().strip('/'),
            "mode": self.mode_combo.get_active_id(),
            "model_type": model_type,
            "model": model_name,
            "vae": vae_name,
            "clip": clip_name,
            "lora": lora_name,
            "lora_model": round(self.lora_model_adj.get_value(), 3),
            "lora_clip": round(self.lora_clip_adj.get_value(), 3),
            "prompt": prompt,
            "neg_prompt": neg,
            "steps": int(self.steps_adj.get_value()),
            "cfg": float(self.cfg_adj.get_value()),
            "denoise": float(self.denoise_adj.get_value()),
            "sampler": self.sampler_combo.get_active_text(),
            "scheduler": self.scheduler_combo.get_active_text(),
            "width": int(self.width_spin.get_value()),
            "height": int(self.height_spin.get_value()),
            "batch": int(self.batch_spin.get_value()),
            "seed": seed,
        }

    def _build_workflow(self, p, server_filename="", server_subfolder=""):
        wf = {}

        # Load model based on type
        if p["model_type"] == "diffusion":
            # Use UNETLoader for diffusion models (Flux, etc.)
            wf["10"] = {"class_type": "UNETLoader", "inputs": {"unet_name": p["model"], "weight_dtype": "default"}}
            model_out = ["10", 0]
        else:
            # Use CheckpointLoaderSimple for checkpoint models
            wf["10"] = {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": p["model"]}}
            model_out = ["10", 0]
            clip_out = ["10", 1]
            vae_out = ["10", 2]

        # Load VAE if specified
        if p["vae"]:
            wf["11"] = {"class_type": "VAELoader", "inputs": {"vae_name": p["vae"]}}
            vae_out = ["11", 0]

        # Load CLIP if specified
        if p["clip"]:
            wf["12"] = {"class_type": "DualCLIPLoader", "inputs": {"clip_name1": p["clip"], "clip_name2": p["clip"], "type": "sd1x"}}
            clip_out = ["12", 0]

        # Load LoRA if specified
        if p["lora"]:
            wf["13"] = {"class_type": "LoraLoader", "inputs": {
                "lora_name": p["lora"],
                "strength_model": p["lora_model"],
                "strength_clip": p["lora_clip"],
                "model": model_out,
                "clip": clip_out
            }}
            model_out = ["13", 0]
            clip_out = ["13", 1]

        # Text encoding
        wf["20"] = {"class_type": "CLIPTextEncode", "inputs": {"text": p["prompt"], "clip": clip_out}}
        wf["21"] = {"class_type": "CLIPTextEncode", "inputs": {"text": p["neg_prompt"], "clip": clip_out}}

        # Image loading for img2img or latent creation for txt2img
        if p["mode"] == "img2img" and server_filename:
            # FIX: Use full path including subfolder for LoadImage
            full_image_path = server_filename
            if server_subfolder:
                full_image_path = f"{server_subfolder}/{server_filename}"
            wf["30"] = {"class_type": "LoadImage", "inputs": {"image": full_image_path}}
            wf["31"] = {"class_type": "VAEEncode", "inputs": {"pixels": ["30", 0], "vae": vae_out}}
            latent_in = ["31", 0]
            denoise = p["denoise"]
        else:
            wf["30"] = {"class_type": "EmptyLatentImage", "inputs": {
                "width": p["width"],
                "height": p["height"],
                "batch_size": p["batch"]
            }}
            latent_in = ["30", 0]
            denoise = 1.0

        # Sampling
        wf["40"] = {"class_type": "KSampler", "inputs": {
            "seed": p["seed"],
            "steps": p["steps"],
            "cfg": p["cfg"],
            "sampler_name": p["sampler"],
            "scheduler": p["scheduler"],
            "denoise": denoise,
            "model": model_out,
            "positive": ["20", 0],
            "negative": ["21", 0],
            "latent_image": latent_in
        }}

        # Decoding and saving
        wf["50"] = {"class_type": "VAEDecode", "inputs": {"samples": ["40", 0], "vae": vae_out}}
        wf["60"] = {"class_type": "SaveImage", "inputs": {"filename_prefix": "GIMP_Docker", "images": ["50", 0]}}

        return wf

    def _upload_image_to_comfy(self, comfy_url, local_path):
        """Upload image to ComfyUI and return (filename, subfolder)."""
        boundary = '----GimpAiDockerBoundary'
        with open(local_path, 'rb') as f:
            file_bytes = f.read()

        # Properly formatted multipart form data
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="image"; filename="gimp_input.png"\r\n'
            f"Content-Type: image/png\r\n"
            f"\r\n"
        ).encode('utf-8') + file_bytes + f"\r\n--{boundary}--\r\n".encode('utf-8')

        req = urllib.request.Request(
            f"{comfy_url}/upload/image",
            data=body,
            headers={'Content-Type': f'multipart/form-data; boundary={boundary}'}
        )

        with urllib.request.urlopen(req, timeout=30) as res:
            resp_data = json.loads(res.read().decode('utf-8'))
            filename = resp_data.get("name", "")
            subfolder = resp_data.get("subfolder", "")
            return filename, subfolder

    def _export_layer_to_png(self, layer, out_path):
        """Export a layer to PNG file."""
        temp_img = None
        try:
            # Create temporary image
            temp_img = Gimp.Image.new(layer.get_width(), layer.get_height(), Gimp.ImageBaseType.RGB)
            temp_layer = layer.copy()
            temp_img.insert_layer(temp_layer, None, 0)

            # Try Gimp.file_save first
            file = Gio.File.new_for_path(out_path)
            try:
                Gimp.file_save(Gimp.RunMode.NONINTERACTIVE, temp_img, file)
                logging.debug(f"Successfully saved using Gimp.file_save to {out_path}")
                return
            except Exception as e:
                logging.warning(f"Gimp.file_save failed ({e}); using PDB fallback.")

            # PDB fallback - temp_img still exists here
            pdb = Gimp.get_pdb()
            proc = pdb.lookup_procedure('file-png-save')
            if not proc:
                raise RuntimeError("file-png-save procedure not found")

            cfg = proc.create_config()
            cfg.set_property('run-mode', Gimp.RunMode.NONINTERACTIVE)
            cfg.set_property('image', temp_img)
            cfg.set_property('file', file)
            layers = temp_img.get_layers()
            cfg.set_property('num-drawables', len(layers))
            cfg.set_property('drawables', Gimp.ObjectArray.new(Gimp.Drawable, layers, False))
            cfg.set_property('interlace', False)
            cfg.set_property('compression', 9)
            cfg.set_property('save-background-color', False)
            cfg.set_property('save-layer-offset', False)
            cfg.set_property('save-transparent-pixels', True)

            result = proc.run(cfg)
            if result.index(0) != Gimp.PDBStatusType.SUCCESS:
                raise RuntimeError(f"file-png-save failed: {result.index(0)}")

        finally:
            # Always cleanup temp_img
            if temp_img is not None:
                temp_img.delete()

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
            # FIX: Unpack both filename and subfolder
            server_filename, server_subfolder = self._upload_image_to_comfy(p["comfy_url"], temp_path)
            logging.debug(f"Uploaded: filename={server_filename}, subfolder={server_subfolder}")
            try:
                os.remove(temp_path)
            except OSError:
                pass
            if not server_filename:
                raise RuntimeError("ComfyUI did not return an uploaded filename.")

        # FIX: Pass both filename and subfolder to workflow builder
        workflow = self._build_workflow(p, server_filename, server_subfolder)

        payload = json.dumps({"client_id": "gimp_docker", "prompt": workflow}).encode('utf-8')
        req = urllib.request.Request(
            f"{p['comfy_url']}/prompt",
            data=payload,
            headers={'Content-Type': 'application/json'}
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
                with urllib.request.urlopen(f"{p['comfy_url']}/history/{prompt_id}", timeout=3) as r:
                    hist = json.loads(r.read().decode('utf-8'))
            except Exception:
                continue
            if prompt_id not in hist:
                continue
            entry = hist[prompt_id]
            status = entry.get("status", {})
            if status.get("status_str") == "error":
                raise RuntimeError(f"ComfyUI error: {status}")
            outputs = entry.get("outputs", {})
            if "60" in outputs:
                imgs = outputs["60"].get("images", [])
                if imgs:
                    info = imgs[0]
                    view_url = (f"{p['comfy_url']}/view?"
                                f"filename={urllib.parse.quote(info['filename'])}"
                                f"&subfolder={urllib.parse.quote(info.get('subfolder', ''))}"
                                f"&type={urllib.parse.quote(info.get('type', 'output'))}")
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

    _processed_files = set()

    def _load_generated_image(self, original_image, temp_out_path, mode):
        """Load the generated PNG and insert it as a new layer into the active image."""
        if temp_out_path in self._processed_files:
            logging.debug(f"Skipping duplicate call for: {temp_out_path}")
            return False
        self._processed_files.add(temp_out_path)
        try:
            logging.debug(f"=== _load_generated_image START ===")
            if not os.path.exists(temp_out_path):
                msg = f"Generated file missing: {temp_out_path}"
                Gimp.message(msg)
                self._set_status(msg)
                GLib.idle_add(self._reset_generate_button, False, "Missing output")
                return False
            file_size = os.path.getsize(temp_out_path)
            if file_size == 0:
                Gimp.message("Generated file is empty (0 bytes).")
                self._set_status("Error: output file is empty")
                GLib.idle_add(self._reset_generate_button, False, "Empty file")
                return False
            gio_file = Gio.File.new_for_path(temp_out_path)
            temp_loaded_img = None
            # ---- Approach 1: Gimp.file_load ----
            try:
                temp_loaded_img = Gimp.file_load(Gimp.RunMode.NONINTERACTIVE, gio_file)
            except Exception as e:
                logging.warning(f"Gimp.file_load failed: {e}")
            # ---- Approach 2: PDB file-png-load ----
            if temp_loaded_img is None:
                try:
                    pdb = Gimp.get_pdb()
                    proc = pdb.lookup_procedure('file-png-load')
                    if proc:
                        cfg = proc.create_config()
                        cfg.set_property('run-mode', Gimp.RunMode.NONINTERACTIVE)
                        cfg.set_property('file', gio_file)
                        result = proc.run(cfg)
                        if result.index(0) == Gimp.PDBStatusType.SUCCESS:
                            temp_loaded_img = result.index(1)
                except Exception as e:
                    logging.exception(f"PDB file-png-load crashed: {e}")
            if temp_loaded_img is None:
                Gimp.message("GIMP failed to parse the image data using all available image decoders.")
                self._set_status("Error: could not load image")
                GLib.idle_add(self._reset_generate_button, False, "File parsing failed")
                return False
            layers = temp_loaded_img.get_layers()
            if not layers:
                Gimp.message("Loaded temporary image contains no layers.")
                temp_loaded_img.delete()
                GLib.idle_add(self._reset_generate_button, False, "No layers in output")
                return False
            source_layer = layers[0]
            target_image = original_image
            # Safe layer generation via GIMP native wrapper method
            new_layer = Gimp.Layer.new_from_drawable(source_layer, target_image)
            import time
            timestamp = time.strftime("%H%M%S")
            new_layer.set_name(f"GimpAI {mode} {timestamp}")
            new_layer.set_visible(True)
            new_layer.set_opacity(100.0)
            new_layer.set_mode(Gimp.LayerMode.NORMAL)
            target_image.insert_layer(new_layer, None, 0)
            try:
                Gimp.displays_flush()
            except Exception:
                pass
            self._set_status(f"✓ Added layer: {new_layer.get_name()}")
            GLib.idle_add(self._reset_generate_button, True)
            return True
        except Exception as e:
            import traceback
            error_details = traceback.format_exc()
            Gimp.message(f"Critical error loading image into GIMP:\n{error_details}")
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
                if 'temp_loaded_img' in locals() and temp_loaded_img is not None:
                    temp_loaded_img.delete()
            except Exception:
                pass
            try:
                GLib.timeout_add(1000, lambda: self._processed_files.discard(temp_out_path) or False)
            except Exception:
                pass

# --- GIMP 3 Plugin Initialization hooks ---
Gimp.main(GimpAiDockablePlugin.__gtype__, sys.argv)
