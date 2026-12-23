import tkinter as tk
from tkinter import scrolledtext, ttk, messagebox
import threading
from datetime import datetime
from config import (
    DEFAULT_MAX_ERROR_PCT,
    _normalize_mac,
    add_miner,
    detect_miners,
    get_miner_defaults,
    get_miners,
    load_config,
    mutate_config,
    remove_miner,
    update_miner,
    validate_global_settings,
    validate_miners,
    validate_scan_range,
)
from autotune import (
    apply_best_settings_for_all,
    clear_recovery_state,
    get_system_info,
    is_apply_best_active,
    is_autotuning_active,
    monitor_and_adjust,
    restart_bitaxe,
    stop_autotuning,
)
import os
import sys
import webbrowser
import platform
import json


def resource_path(relative_path):
    """Get absolute path to resource (for PyInstaller compatibility)"""
    base_path = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_path, relative_path)


class BitaxeAutotuningApp:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Bitaxe Multi Autotuner")
        self.root.geometry("1300x700")

        if platform.system() == "Windows":
            try:
                self.root.iconbitmap(resource_path("bitaxe_icon.ico"))
            except (OSError, tk.TclError):
                pass  # Icon loading can silently fail if not found or invalid

        self.root.config(bg="black")
        self.root.resizable(True, True)

        self.running = False
        self.threads = []
        self.stop_event = None
        self._shutdown_event = threading.Event()
        self._display_refresh_in_progress = False
        self._display_after_id = None
        self._apply_best_in_progress = False

        # Enable Full-Screen Toggle
        self.root.bind("<F11>", self.toggle_fullscreen)
        self.root.bind("<Escape>", self.exit_fullscreen)

        self.global_settings_window = None
        self.autotuner_window = None

        # UI Layout
        tk.Label(self.root, text="- Bitaxe Multi-AutoTuner -", font=("Arial", 18, "bold"), bg="black", fg="gold").pack(
            pady=10)

        # Apply Themed Style for Treeview
        style = ttk.Style()
        style.configure("Treeview.Heading", font=("Arial", 10, "bold"), background="black")
        style.configure("Treeview", rowheight=25)
        style.map("Treeview", background=[("selected", "gold")])

        # Miner Configuration Table
        # Note: miners are uniquely tracked by MAC address (stable) rather than IP (which may change).
        self.tree = ttk.Treeview(self.root, columns=(
            "Nickname", "Type", "IP", "MAC", "Applied Freq", "Current Voltage mVA", "Current Temp",
            "VR Temp", "Current Hash Rate", "Current Watts", "Target Hash Rate"
        ), show="headings", height=5, style="Treeview")

        # Add Column Headings
        for col in self.tree["columns"]:
            self.tree.heading(col, text=col, anchor="center")
            self.tree.column(col, width=120, anchor="center")

        self.tree.pack(pady=5, fill=tk.BOTH, expand=True)

        # Row Striping
        self.tree.tag_configure("evenrow", background="#f0f0f0")
        self.tree.tag_configure("oddrow", background="white")

        # Control Buttons Section (Frame for Scan, Settings, Add, Remove, Save, AutoTuner)
        control_frame = tk.Frame(self.root, bg="black")
        control_frame.pack(fill=tk.X, pady=5)

        # Centering container for buttons
        control_inner_frame = tk.Frame(control_frame, bg="black")
        control_inner_frame.pack(expand=True)

        button_style = {
            "font": ("Arial", 10),
            "width": 15,
            "bg": "gold",
            "highlightbackground": "black",
            "relief": tk.FLAT
        }

        # Create buttons
        self.scan_button = tk.Button(control_inner_frame, text="Scan Network", command=self.scan_network,
                                     **button_style)
        self.add_button = tk.Button(control_inner_frame, text="Add Miner", command=self.add_miner, **button_style)
        self.delete_button = tk.Button(control_inner_frame, text="Remove Miner", command=self.delete_miner,
                                       **button_style)
        self.global_settings_button = tk.Button(control_inner_frame, text="Global Settings",
                                                command=self.open_global_settings, **button_style)
        self.autotuner_settings_button = tk.Button(control_inner_frame, text="AutoTuner Settings",
                                                   command=self.open_autotuner_settings, **button_style)
        self.save_settings_button = tk.Button(control_inner_frame, text="Save Settings", command=self.save_settings,
                                              **button_style)

        self.apply_best_button = tk.Button(control_inner_frame, text="Apply Best Settings", command=self.apply_best_settings, **button_style)

        # Use grid layout to center buttons
        self.scan_button.grid(row=0, column=0, padx=5, pady=5)
        self.add_button.grid(row=0, column=1, padx=5, pady=5)
        self.delete_button.grid(row=0, column=2, padx=5, pady=5)
        self.global_settings_button.grid(row=0, column=3, padx=5, pady=5)
        self.autotuner_settings_button.grid(row=0, column=4, padx=5, pady=5)
        self.save_settings_button.grid(row=0, column=5, padx=5, pady=5)
        self.apply_best_button.grid(row=0, column=6, padx=5, pady=5)

        # Center the button container inside control_frame
        control_inner_frame.pack(anchor="center")

        # Start/Stop Buttons Section
        start_stop_frame = tk.Frame(self.root, bg="black")
        start_stop_frame.pack(fill=tk.X, pady=5)

        start_stop_inner_frame = tk.Frame(start_stop_frame, bg="black")
        start_stop_inner_frame.pack(expand=True)

        self.start_button = tk.Button(start_stop_inner_frame, text="Start Autotuner", command=self.start_autotuning,
                                      font=("Arial", 10, "bold"), width=15, bg="gold")
        self.stop_button = tk.Button(start_stop_inner_frame, text="Stop Autotuner", command=self.stop_autotuning,
                                     font=("Arial", 10, "bold"), width=15, bg="gold")


        # Use grid layout to center buttons
        self.start_button.grid(row=0, column=0, padx=5, pady=5)
        self.stop_button.grid(row=0, column=1, padx=5, pady=5)

        # Center the button container
        start_stop_inner_frame.pack(anchor="center")

        # Create a right-click menu for interacting with a miner
        self.tree_menu = tk.Menu(self.root, tearoff=0)
        self.tree_menu.add_command(label="Edit Miner Settings", command=self.edit_miner_settings)  # Added Edit Miner
        self.tree_menu.add_command(label="Refresh", command=self.refresh_selected_miner)
        self.tree_menu.add_command(label="Restart Miner", command=self.restart_selected_miner)
        self.tree_menu.add_command(label="Clear Recovery Lockout", command=self.clear_selected_recovery)
        self.tree_menu.add_separator()
        self.tree_menu.add_command(label="Open Miner Web UI", command=self.open_miner_webpage)

        # Bind right-click event to the miner table
        self.tree.bind("<Button-3>", self.show_tree_menu)

        # Log Output
        self.log_output = scrolledtext.ScrolledText(self.root, width=100, height=15, bg="white")
        self.log_output.pack(pady=5, fill=tk.BOTH, expand=True)

        # Map miner identifier (MAC preferred, IP fallback) to Treeview row ID
        self.tree_items_by_id = {}

        # Load miners from config.json on startup
        self.load_miners_from_config()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        threading.Thread(target=self.daily_reset_watcher, daemon=True).start()

    def open_miner_webpage(self):
        """Opens the selected miner's IP address in the default web browser."""
        selected_item = self.tree.selection()
        if not selected_item:
            messagebox.showwarning("No Selection", "Please select a miner to open.")
            return

        values = self.tree.item(selected_item, "values")
        ip = values[2]
        url = f"http://{ip}"
        self.log_message(f"Opening web UI for miner at {ip}", "info")
        webbrowser.open(url)

    def scan_network(self):
        """Opens a window to allow the user to enter a custom IP range for scanning."""
        scan_window = tk.Toplevel(self.root)
        scan_window.title("Scan Network")
        scan_window.geometry("400x200")
        if platform.system() == "Windows":
            try:
                scan_window.iconbitmap(resource_path("bitaxe_icon.ico"))
            except (OSError, tk.TclError):
                pass  # Icon loading can silently fail if not found or invalid

        scan_window.config(bg="white")

        tk.Label(scan_window, text="Enter IP Range to Scan", font=("Arial", 12, "bold"), bg="white").pack(pady=10)

        # Input Fields
        tk.Label(scan_window, text="Starting IP:", bg="white", font=("Arial", 10)).pack()
        start_ip_entry = tk.Entry(scan_window, width=20)
        start_ip_entry.pack(pady=2)

        tk.Label(scan_window, text="Ending IP:", bg="white", font=("Arial", 10)).pack()
        end_ip_entry = tk.Entry(scan_window, width=20)
        end_ip_entry.pack(pady=2)

        def start_scan():
            """Starts the scan with user-defined IP range."""
            start_ip = start_ip_entry.get().strip()
            end_ip = end_ip_entry.get().strip()

            if not start_ip or not end_ip:
                messagebox.showerror("Error", "Both Starting IP and Ending IP are required.")
                return
            try:
                start_ip, end_ip, _ = validate_scan_range(start_ip, end_ip)
            except ValueError as exc:
                messagebox.showerror("Invalid Scan Range", str(exc))
                return

            self.log_message(f"Scanning network from {start_ip} to {end_ip}...", "info")
            scan_window.destroy()  # Close the scan window

            # Disable scan button while scanning
            self.scan_button.config(state=tk.DISABLED)

            # Background scanning process
            def scan_task():
                try:
                    detect_miners(start_ip, end_ip)
                    self.root.after(0, self.load_miners_from_config)
                except Exception as exc:
                    self.log_message(f"Network scan failed: {exc}", "error")
                finally:
                    self.root.after(0, lambda: self.scan_button.config(state=tk.NORMAL))

            threading.Thread(target=scan_task, daemon=True).start()

        tk.Button(scan_window, text="Start Scan", font=("Arial", 10), command=start_scan, bg="gold").pack(pady=10)

    def load_miners_from_config(self):
        """Loads miners from config.json into the UI."""
        self.tree.delete(*self.tree.get_children())  # Clear existing entries
        miners = get_miners()

        self.tree_items_by_id.clear()

        for miner in miners:
            target = miner.get("target_hashrate", "")
            target_disp = f"{target} GH/s" if target not in (None, "", "-") else "-"

            ip = miner.get("ip", "")
            mac = _normalize_mac(miner.get("mac", ""))
            miner_id = mac or ip

            values = (
                miner.get("nickname", f"Miner-{ip}"),
                miner.get("type", "Unknown"),
                ip,
                mac or "-",
                "-", "-", "-", "-", "-", "-", target_disp
            )
            item_id = self.tree.insert("", "end", values=values)
            self.tree_items_by_id[miner_id] = item_id

        self.log_message(f"Loaded {len(miners)} miners.", "success")

    def add_miner(self):
        """Opens a window to manually add a miner."""
        add_window = tk.Toplevel(self.root)
        add_window.title("Add Miner")
        add_window.geometry("400x200")
        if platform.system() == "Windows":
            try:
                add_window.iconbitmap(resource_path("bitaxe_icon.ico"))
            except (OSError, tk.TclError):
                pass  # Icon loading can silently fail if not found or invalid

        add_window.config(bg="white")

        tk.Label(add_window, text="Nickname:", bg="white", font=("Arial", 10)).grid(row=0, column=0, sticky="w",
                                                                                    padx=10)
        nickname_entry = tk.Entry(add_window, width=20)
        nickname_entry.grid(row=0, column=1, padx=10, pady=2)

        tk.Label(add_window, text="IP Address:", bg="white", font=("Arial", 10)).grid(row=1, column=0, sticky="w",
                                                                                      padx=10)
        ip_entry = tk.Entry(add_window, width=20)
        ip_entry.grid(row=1, column=1, padx=10, pady=2)

        def add_entry():
            nickname = nickname_entry.get().strip()
            ip = ip_entry.get().strip()
            if not ip:
                messagebox.showerror("Error", "IP Address is required.")
                return

            try:
                add_miner("Unknown", ip, nickname)
            except ValueError as exc:
                messagebox.showerror("Invalid Miner", str(exc))
                return
            # Reload miners so MAC/type can be filled from the device
            self.load_miners_from_config()
            messagebox.showinfo("Success", f"Miner {nickname} added successfully.")
            add_window.destroy()

        tk.Button(add_window, text="Add", font=("Arial", 10), command=add_entry, bg="white").grid(
            row=2, column=0, columnspan=2, pady=10)

    def delete_miner(self):
        """Deletes the selected miner from the UI and config.json."""
        if self.running or is_autotuning_active():
            messagebox.showwarning("Autotuner Running", "Stop autotuning before removing miners.")
            return
        selected_items = self.tree.selection()

        if not selected_items:
            messagebox.showwarning("No Selection", "Please select a miner to delete.")
            return

        confirmation = messagebox.askyesno("Delete Miner", "Are you sure you want to remove the selected miner(s)?")
        if not confirmation:
            return

        for item in selected_items:
            values = self.tree.item(item, "values")
            ip = values[2]
            mac = _normalize_mac(values[3]) if len(values) > 3 else ""
            miner_id = mac or ip

            # Remove from config by ID (MAC preferred)
            remove_miner(miner_id)

        self.load_miners_from_config()
        self.log_message("Miner(s) removed successfully.", "success")

    def refresh_selected_miner(self):
        """Fetches and updates real-time data for the selected miner."""
        selected_item = self.tree.selection()

        if not selected_item:
            messagebox.showwarning("No Selection", "Please select a miner to refresh.")
            return

        values = self.tree.item(selected_item, "values")
        ip = values[2]  # Extract miner's IP address
        mac = _normalize_mac(values[3]) if len(values) > 3 else ""
        miner_id = mac or ip

        self.log_message(f"Refreshing data for miner at {ip}...", "info")

        def worker():
            miner_data = get_system_info(ip)

            def apply_result():
                if isinstance(miner_data, str):
                    self.log_message(miner_data, "error")
                    return
                try:
                    new_hashrate = f"{float(miner_data.get('hashRate', 0)):.2f} GH/s"
                    new_power = f"{float(miner_data.get('power', 0)):.2f} W"
                except (TypeError, ValueError):
                    new_hashrate = new_power = "-"
                updated_values = list(self.tree.item(selected_item, "values"))
                updated_values[4] = miner_data.get("frequency", "-")
                updated_values[5] = miner_data.get(
                    "coreVoltageActual", miner_data.get("coreVoltage", "-")
                )
                updated_values[6] = f"{miner_data.get('temp', '-')}°C"
                updated_values[7] = f"{miner_data.get('vrTemp', '-')}°C"
                updated_values[8] = new_hashrate
                updated_values[9] = new_power
                target = get_miner_defaults(miner_id).get("target_hashrate", "")
                if len(updated_values) > 10:
                    updated_values[10] = (
                        f"{target} GH/s" if target not in (None, "", "-") else "-"
                    )
                self.tree.item(selected_item, values=updated_values)
                self.log_message(f"Refreshed data for miner at {ip}.", "success")

            try:
                self.root.after(0, apply_result)
            except tk.TclError:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def edit_miner_settings(self):
        """Opens a window to edit a miner's nickname, type, and IP address."""
        if self.running or is_autotuning_active():
            messagebox.showwarning(
                "Autotuner Running", "Stop autotuning before changing miner identities."
            )
            return
        selected_item = self.tree.selection()
        if not selected_item:
            messagebox.showwarning("No Selection", "Please select a miner first.")
            return

        values = self.tree.item(selected_item, "values")
        miner_nickname = values[0]  # Nickname
        miner_type = values[1]  # Type
        miner_ip = values[2]  # IP Address
        miner_mac = _normalize_mac(values[3]) if len(values) > 3 else ""

        edit_window = tk.Toplevel(self.root)
        edit_window.title("Edit Miner Settings")
        edit_window.geometry("400x250")
        edit_window.config(bg="white")

        tk.Label(edit_window, text="Edit Miner Settings", font=("Arial", 12, "bold"), bg="white").pack(pady=10)

        # Input Fields
        tk.Label(edit_window, text="Nickname:", bg="white", font=("Arial", 10)).pack()
        nickname_entry = tk.Entry(edit_window, width=30)
        nickname_entry.insert(0, miner_nickname)
        nickname_entry.pack(pady=2)

        tk.Label(edit_window, text="Miner Type:", bg="white", font=("Arial", 10)).pack()
        type_entry = tk.Entry(edit_window, width=30)
        type_entry.insert(0, miner_type)
        type_entry.pack(pady=2)

        tk.Label(edit_window, text="IP Address:", bg="white", font=("Arial", 10)).pack()
        ip_entry = tk.Entry(edit_window, width=30)
        ip_entry.insert(0, miner_ip)
        ip_entry.pack(pady=2)

        def save_miner_settings():
            """Save the updated miner settings."""
            new_nickname = nickname_entry.get().strip()
            new_type = type_entry.get().strip()
            new_ip = ip_entry.get().strip()

            if not new_ip:
                messagebox.showerror("Error", "IP Address is required.")
                return

            miner_id = miner_mac or miner_ip
            try:
                updated = update_miner(
                    miner_id,
                    {"nickname": new_nickname, "type": new_type, "ip": new_ip},
                )
            except ValueError as exc:
                messagebox.showerror("Invalid Miner", str(exc))
                return
            if not updated:
                messagebox.showerror("Miner Not Found", "This miner is no longer configured.")
                return
            self.log_message(f"Updated miner settings: {new_nickname} ({new_type}) at {new_ip}", "success")
            edit_window.destroy()
            self.load_miners_from_config()  # Refresh UI

        tk.Button(edit_window, text="Save", font=("Arial", 10), command=save_miner_settings, bg="gold").pack(pady=10)

    def open_global_settings(self):
        """Opens a settings window for modifying global autotuner parameters."""
        if self.global_settings_window and tk.Toplevel.winfo_exists(self.global_settings_window):
            self.global_settings_window.lift()
            return

        self.global_settings_window = tk.Toplevel(self.root)
        self.global_settings_window.title("Global Settings")
        # Geometry is finalized dynamically after widgets are added.

        # Platform-safe icon handling
        if platform.system() == "Windows":
            try:
                self.global_settings_window.iconbitmap(resource_path("bitaxe_icon.ico"))
            except (OSError, tk.TclError):
                pass  # Skip icon if loading fails


        self.global_settings_window.config(bg="white")

        settings_container = tk.Frame(self.global_settings_window, bg="white")
        settings_container.pack(fill=tk.BOTH, expand=True)
        settings_canvas = tk.Canvas(
            settings_container,
            bg="white",
            highlightthickness=0,
        )
        settings_scrollbar = tk.Scrollbar(
            settings_container,
            orient="vertical",
            command=settings_canvas.yview,
        )
        settings_content = tk.Frame(settings_canvas, bg="white")
        settings_window_id = settings_canvas.create_window(
            (0, 0),
            window=settings_content,
            anchor="nw",
        )
        settings_content.bind(
            "<Configure>",
            lambda _event: settings_canvas.configure(
                scrollregion=settings_canvas.bbox("all")
            ),
        )
        settings_canvas.bind(
            "<Configure>",
            lambda event: settings_canvas.itemconfigure(
                settings_window_id,
                width=event.width,
            ),
        )
        settings_canvas.configure(yscrollcommand=settings_scrollbar.set)
        settings_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        settings_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        def on_close():
            self.global_settings_window.destroy()
            self.global_settings_window = None

        def save_global_settings():
            """Saves global settings to config.json."""
            try:
                new_settings = {}
                for key, entry in settings_entries.items():
                    raw = entry.get().strip()
                    blankable_keys = {
                        "weather_postal_code",
                        "weather_latitude",
                        "weather_longitude",
                    }
                    if raw == "" and key in blankable_keys:
                        new_settings[key] = ""
                        continue
                    if raw == "":
                        continue
                    float_keys = {
                        "hashrate_drop_threshold_pct",
                        "hypertune_noise_floor_pct",
                        "hypertune_efficiency_hashrate_tolerance_pct",
                        "hypertune_error_warning_pct",
                        "hypertune_temperature_guardband_c",
                        "hypertune_vr_temperature_guardband_c",
                        "hypertune_max_temperature_slope_c_per_min",
                        "hypertune_max_vr_temperature_slope_c_per_min",
                        "hypertune_timing_min_domain_ratio",
                        "hypertune_timing_collapse_domain_ratio",
                        "hypertune_timing_collapse_window_fraction",
                        "hypertune_timing_min_expected_yield_ratio",
                        "hypertune_timing_material_error_improvement_pct",
                        "hypertune_timing_material_domain_improvement",
                        "hypertune_timing_material_hashrate_improvement_pct",
                        "hypertune_timing_temperature_guardband_c",
                        "hypertune_timing_vr_temperature_guardband_c",
                        "hypertune_timing_max_power_fraction",
                        "hypertune_timing_max_fan_pct",
                        "hypertune_timing_min_actual_voltage_delta_mv",
                        "hypertune_timing_environment_retry_delta_c",
                        "hypertune_log_rotate_mb",
                        "weather_latitude",
                        "weather_longitude",
                        "recovery_environment_cooler_margin_c",
                    }
                    if key in {
                        "hypertune_cooling_profile",
                        "weather_postal_code",
                        "weather_country_code",
                    }:
                        new_settings[key] = raw
                    elif key in float_keys:
                        new_settings[key] = float(raw)
                    else:
                        new_settings[key] = int(float(raw))
                new_settings["enforce_safe_pairing"] = enforce_var.get()
                new_settings["daily_reset_enabled"] = reset_var.get()
                new_settings["daily_reset_time"] = time_entry.get().strip()
                new_settings["flatline_detection_enabled"] = flatline_var.get()
                new_settings["flatline_hashrate_repeat_count"] = int(flatline_entry.get())
                new_settings["crash_recovery_enabled"] = recovery_var.get()
                new_settings["recovery_safe_start_enabled"] = safe_start_var.get()
                new_settings["hypertune_enabled"] = hypertune_var.get()
                new_settings["fan_telemetry_enabled"] = fan_telemetry_var.get()
                new_settings["hypertune_efficiency_enabled"] = hypertune_efficiency_var.get()
                new_settings["hypertune_mode"] = hypertune_mode_var.get()
                new_settings["hypertune_structured_logging_enabled"] = structured_logging_var.get()
                new_settings["hypertune_capture_active_samples"] = capture_active_samples_var.get()
                new_settings["hypertune_require_commission_for_active"] = require_commission_var.get()
                new_settings["hypertune_timing_margin_enabled"] = timing_margin_var.get()
                new_settings["weather_tracking_enabled"] = weather_tracking_var.get()
                new_settings["weather_provider"] = "open_meteo"
                new_settings["recovery_policy_mode"] = recovery_policy_mode_var.get()
                validated = validate_global_settings(new_settings)
                mutate_config(lambda current: current.update(validated))
                messagebox.showinfo("Success", "Settings updated successfully.")
                self.global_settings_window.destroy()
                self.log_message("Global settings updated.", "success")
            except ValueError as exc:
                messagebox.showerror("Invalid Settings", str(exc))

        self.global_settings_window.protocol("WM_DELETE_WINDOW", on_close)

        tk.Label(
            settings_content,
            text="Modify Settings",
            font=("Arial", 12, "bold"),
            bg="white",
            fg="black"
        ).pack(pady=10)

        config = load_config()

        settings_entries = {}
        settings_fields = {
            "voltage_step": "Voltage Step (mV):",
            "frequency_step": "Frequency Step (MHz):",
            "monitor_interval": "Monitor Interval (sec):",
            "default_target_temp": "Default Target Temp (°C):",
            "temp_tolerance": "Temp Tolerance (°C):",
            "refresh_interval": "Evidence Window (sec):",
            "autotune_settle_time": "Autotuner Settle Time (sec):",
            "hypertune_coarse_frequency_step_mhz": "Hypertune Coarse Step (MHz):",
            "hypertune_voltage_step_mv": "Hypertune Voltage Step (mV):",
            "hypertune_cooling_profile": "Cooling Profile Label:",
            "hypertune_challenger_confirmations": "Challenger Confirmations:",
            "hypertune_qualification_windows": "Qualification Windows:",
            "hypertune_noise_floor_pct": "Hashrate Noise Floor (%):",
            "hypertune_efficiency_hashrate_tolerance_pct": "Efficiency Hash Tolerance (%):",
            "hypertune_error_warning_pct": "Leading Error Warning (%):",
            "hypertune_temperature_guardband_c": "ASIC Temperature Guardband (°C):",
            "hypertune_vr_temperature_guardband_c": "VR Temperature Guardband (°C):",
            "hypertune_max_temperature_slope_c_per_min": "Max ASIC Temp Slope (°C/min):",
            "hypertune_max_vr_temperature_slope_c_per_min": "Max VR Temp Slope (°C/min):",
            "hypertune_event_queue_size": "Structured Log Queue Size:",
            "hypertune_log_rotate_mb": "Structured Log Rotation (MB):",
            "hypertune_log_retention_days": "Structured Log Retention (days):",
            "hypertune_incident_buffer_seconds": "Incident Buffer (sec):",
            "hypertune_setting_verify_timeout_seconds": "Setting Verify Timeout (sec):",
            "hypertune_commission_baseline_windows": "Commission Baseline Windows:",
            "hypertune_commission_frequency_step_mhz": "Commission Reversible Step (MHz):",
            "hypertune_commission_confirmations": "Commission Confirmations:",
            "hypertune_commission_max_duration_seconds": "Commission Max Duration (sec):",
            "hypertune_commission_receipt_max_age_hours": "Commission Receipt Max Age (hours):",
            "hypertune_bridge_frequency_step_mhz": "Active Bridge Step (MHz):",
            "hypertune_timing_voltage_step_mv": "Timing-Margin Voltage Step (mV):",
            "hypertune_timing_max_voltage_boost_mv": "Timing-Margin Maximum Boost (mV):",
            "hypertune_timing_max_no_improvement_steps": "Timing No-Improvement Steps:",
            "hypertune_timing_confirmation_windows": "Timing Confirmation Windows:",
            "hypertune_timing_error_trigger_windows": "Timing Error Trigger Windows:",
            "hypertune_timing_domain_trigger_windows": "Timing Domain Trigger Windows:",
            "hypertune_timing_yield_trigger_windows": "Timing Yield Trigger Windows:",
            "hypertune_timing_retry_cooldown_seconds": "Timing Pair Cooldown (sec):",
            "hypertune_timing_min_domain_ratio": "Minimum Healthy Domain Ratio:",
            "hypertune_timing_collapse_domain_ratio": "Collapsed Domain Ratio:",
            "hypertune_timing_collapse_window_fraction": "Collapse Window Fraction:",
            "hypertune_timing_min_expected_yield_ratio": "Minimum Expected Yield Ratio:",
            "hypertune_timing_material_error_improvement_pct": "Material Error Improvement (%):",
            "hypertune_timing_material_domain_improvement": "Material Domain Improvement:",
            "hypertune_timing_material_hashrate_improvement_pct": "Material Hashrate Improvement (%):",
            "hypertune_timing_temperature_guardband_c": "Timing ASIC Guardband (°C):",
            "hypertune_timing_vr_temperature_guardband_c": "Timing VR Guardband (°C):",
            "hypertune_timing_max_power_fraction": "Timing Maximum Power Fraction:",
            "hypertune_timing_max_fan_pct": "Timing Maximum Fan (%):",
            "hypertune_timing_min_actual_voltage_delta_mv": "Minimum Actual VCORE Change (mV):",
            "hypertune_timing_environment_retry_delta_c": "Environment Retry Delta (°C):",
            "hashrate_drop_threshold_pct": "Hash rate Drop Threshold (%):",
            "hashrate_drop_consecutive_sample_sets": "Hash rate Drop consecutive sample sets:",
            "recovery_startup_soak_seconds": "Safe Startup Soak (sec):",
            "recovery_zero_hash_seconds": "Recovery Zero-Hash Delay (sec):",
            "recovery_verify_seconds": "Recovery Healthy Soak (sec):",
            "recovery_boot_timeout_seconds": "Recovery Boot Timeout (sec):",
            "recovery_cooldown_seconds": "Post-Crash Cooldown (sec):",
            "recovery_max_restarts": "Max Recovery Restarts / Window:",
            "recovery_max_crashes": "Crashes Before Safe Hold:",
            "recovery_derate_step_mhz": "Failed-Profile Derate (MHz):",
            "recovery_probation_healthy_windows": "Recovery Probation Healthy Windows:",
            "recovery_probation_release_step_mhz": "Recovery Release Step (MHz):",
            "recovery_regulator_alternate_voltage_delta_mv": "Regulator Alternate Voltage Delta (mV):",
            "recovery_zero_hash_quarantine_seconds": "Zero-Hash Constraint Duration (sec):",
            "recovery_unexpected_reset_quarantine_seconds": "Unexpected-Reset Constraint Duration (sec):",
            "recovery_recurrence_window_seconds": "Recovery Recurrence Window (sec):",
            "recovery_escalation_containment_seconds": "Repeat-Failure Containment (sec):",
            "recovery_environment_cooler_margin_c": "Cooler-Weather Qualification Margin (°C):",
            "weather_postal_code": "Weather Postal / ZIP Code:",
            "weather_country_code": "Weather Country Code:",
            "weather_latitude": "Weather Exact Latitude (optional):",
            "weather_longitude": "Weather Exact Longitude (optional):",
            "weather_poll_seconds": "Weather Poll Interval (sec):",
            "weather_max_age_seconds": "Weather Maximum Age (sec):",
        }

        input_frame = tk.Frame(settings_content, bg="white")
        input_frame.pack(padx=20, pady=10, fill=tk.X)

        for key, label_text in settings_fields.items():
            row_frame = tk.Frame(input_frame, bg="white")
            row_frame.pack(fill=tk.X, pady=2)

            tk.Label(row_frame, text=label_text, font=("Arial", 11), bg="white", fg="black").pack(side=tk.LEFT)

            entry = tk.Entry(row_frame, font=("Arial", 11), width=10, bg="white", fg="black", insertbackground="black")
            entry.insert(0, str(config.get(key, "")))
            entry.pack(side=tk.RIGHT, padx=10)
            settings_entries[key] = entry

        enforce_var = tk.BooleanVar(value=config.get("enforce_safe_pairing", False))
        tier_checkbox = tk.Checkbutton(
            settings_content,
            text="Enforce Safe Frequency/Voltage Tiers (from 'cpu_voltage_scaling_safeguards.xlsx')",
            variable=enforce_var,
            font=("Arial", 10),
            bg="white",
            fg="black",
            selectcolor="white",
            activebackground="white",
            activeforeground="black"
        )
        tier_checkbox.pack(pady=5)

        reset_var = tk.BooleanVar(value=config.get("daily_reset_enabled", False))
        reset_checkbox = tk.Checkbutton(
            settings_content,
            text="Enable Daily Miner Reset",
            variable=reset_var,
            font=("Arial", 10),
            bg="white",
            fg="black",
            selectcolor="white",
            activebackground="white",
            activeforeground="black"
        )
        reset_checkbox.pack(pady=5)

        tk.Label(
            settings_content,
            text="Daily Reset Time (HH:MM, 24-hour format):",
            font=("Arial", 10),
            bg="white",
            fg="black"
        ).pack()
        time_entry = tk.Entry(settings_content, font=("Arial", 10), width=10, bg="white", fg="black",
                              insertbackground="black")
        time_entry.insert(0, config.get("daily_reset_time", "03:00"))
        time_entry.pack(pady=2)

        flatline_var = tk.BooleanVar(value=config.get("flatline_detection_enabled", True))
        flatline_checkbox = tk.Checkbutton(
            settings_content,
            text="Enable Flatline Hashrate Detection",
            variable=flatline_var,
            font=("Arial", 10),
            bg="white",
            fg="black",
            selectcolor="white",
            activebackground="white",
            activeforeground="black"
        )
        flatline_checkbox.pack(pady=5)

        tk.Label(
            settings_content,
            text="Flatline Repeat Count (e.g. 5):",
            font=("Arial", 10),
            bg="white",
            fg="black"
        ).pack()
        flatline_entry = tk.Entry(settings_content, font=("Arial", 10), width=10, bg="white", fg="black",
                                  insertbackground="black")
        flatline_entry.insert(0, str(config.get("flatline_hashrate_repeat_count", 5)))
        flatline_entry.pack(pady=2)

        recovery_var = tk.BooleanVar(value=config.get("crash_recovery_enabled", True))
        recovery_checkbox = tk.Checkbutton(
            settings_content,
            text="Enable Fault-Aware Crash Recovery",
            variable=recovery_var,
            font=("Arial", 10, "bold"),
            bg="white",
            fg="black",
            selectcolor="white",
            activebackground="white",
            activeforeground="black",
        )
        recovery_checkbox.pack(pady=5)

        safe_start_var = tk.BooleanVar(
            value=config.get("recovery_safe_start_enabled", True)
        )
        safe_start_checkbox = tk.Checkbutton(
            settings_content,
            text="Start Tuning at Recovery Profile, Then Ramp",
            variable=safe_start_var,
            font=("Arial", 10),
            bg="white",
            fg="black",
            selectcolor="white",
            activebackground="white",
            activeforeground="black",
        )
        safe_start_checkbox.pack(pady=5)

        fan_telemetry_var = tk.BooleanVar(
            value=config.get("fan_telemetry_enabled", True)
        )
        tk.Checkbutton(
            settings_content,
            text="Use AxeOS Fan Telemetry (disable for external cooling; per-miner overrides win)",
            variable=fan_telemetry_var,
            font=("Arial", 10),
            bg="white",
        ).pack(pady=5)

        recovery_policy_frame = tk.Frame(settings_content, bg="white")
        recovery_policy_frame.pack(fill=tk.X, padx=20, pady=5)
        tk.Label(
            recovery_policy_frame,
            text="Recovery Policy:",
            font=("Arial", 10, "bold"),
            bg="white",
            fg="black",
        ).pack(side=tk.LEFT)
        recovery_policy_mode_var = tk.StringVar(
            value=config.get("recovery_policy_mode", "adaptive")
        )
        ttk.Combobox(
            recovery_policy_frame,
            textvariable=recovery_policy_mode_var,
            values=("legacy", "shadow", "adaptive"),
            state="readonly",
            width=16,
        ).pack(side=tk.RIGHT, padx=10)

        weather_tracking_var = tk.BooleanVar(
            value=config.get("weather_tracking_enabled", True)
        )
        tk.Checkbutton(
            settings_content,
            text="Track Outdoor Weather Context (Open-Meteo)",
            variable=weather_tracking_var,
            font=("Arial", 10, "bold"),
            bg="white",
            fg="black",
            selectcolor="white",
            activebackground="white",
            activeforeground="black",
        ).pack(pady=5)

        mode_frame = tk.Frame(settings_content, bg="white")
        mode_frame.pack(fill=tk.X, padx=20, pady=5)
        tk.Label(
            mode_frame,
            text="Legacy Mode Default (per-miner Mode wins):",
            font=("Arial", 10, "bold"),
            bg="white",
            fg="black",
        ).pack(side=tk.LEFT)
        hypertune_mode_var = tk.StringVar(
            value=config.get("hypertune_mode", "observe")
        )
        mode_selector = ttk.Combobox(
            mode_frame,
            textvariable=hypertune_mode_var,
            values=("observe", "commission", "active"),
            state="readonly",
            width=16,
        )
        mode_selector.pack(side=tk.RIGHT, padx=10)

        hypertune_var = tk.BooleanVar(value=config.get("hypertune_enabled", True))
        tk.Checkbutton(
            settings_content,
            text="Enable Reversible Frontier Hypertuning",
            variable=hypertune_var,
            font=("Arial", 10, "bold"),
            bg="white",
            fg="black",
            selectcolor="white",
            activebackground="white",
            activeforeground="black",
        ).pack(pady=5)

        structured_logging_var = tk.BooleanVar(
            value=config.get("hypertune_structured_logging_enabled", True)
        )
        tk.Checkbutton(
            settings_content,
            text="Enable Structured Session / Trial Logging",
            variable=structured_logging_var,
            font=("Arial", 10, "bold"),
            bg="white",
            fg="black",
            selectcolor="white",
            activebackground="white",
            activeforeground="black",
        ).pack(pady=5)

        capture_active_samples_var = tk.BooleanVar(
            value=config.get("hypertune_capture_active_samples", False)
        )
        tk.Checkbutton(
            settings_content,
            text="Persist Every Telemetry Poll in Active Mode",
            variable=capture_active_samples_var,
            font=("Arial", 10),
            bg="white",
            fg="black",
            selectcolor="white",
            activebackground="white",
            activeforeground="black",
        ).pack(pady=5)

        require_commission_var = tk.BooleanVar(
            value=config.get("hypertune_require_commission_for_active", True)
        )
        tk.Checkbutton(
            settings_content,
            text="Require Passed Commission Receipt for Active",
            variable=require_commission_var,
            font=("Arial", 10, "bold"),
            bg="white",
            fg="black",
            selectcolor="white",
            activebackground="white",
            activeforeground="black",
        ).pack(pady=5)

        timing_margin_var = tk.BooleanVar(
            value=config.get("hypertune_timing_margin_enabled", True)
        )
        tk.Checkbutton(
            settings_content,
            text="Enable Domain-Aware Timing-Margin Recovery",
            variable=timing_margin_var,
            font=("Arial", 10, "bold"),
            bg="white",
            fg="black",
            selectcolor="white",
            activebackground="white",
            activeforeground="black",
        ).pack(pady=5)

        hypertune_efficiency_var = tk.BooleanVar(
            value=config.get("hypertune_efficiency_enabled", True)
        )
        tk.Checkbutton(
            settings_content,
            text="Optimize Efficiency After Maximum TH/s",
            variable=hypertune_efficiency_var,
            font=("Arial", 10),
            bg="white",
            fg="black",
            selectcolor="white",
            activebackground="white",
            activeforeground="black",
        ).pack(pady=5)

        tk.Button(
            settings_content,
            text="Save",
            font=("Arial", 10),
            width=10,
            bg="gold",
            command=save_global_settings
        ).pack(pady=10)

        # Dynamically size window so all options are visible with minimal unused space
        self.global_settings_window.update_idletasks()
        req_w = settings_content.winfo_reqwidth() + 60
        req_h = settings_content.winfo_reqheight() + 30
        scr_w = int(self.global_settings_window.winfo_screenwidth() * 0.9)
        scr_h = int(self.global_settings_window.winfo_screenheight() * 0.9)
        w = min(req_w, scr_w)
        h = min(req_h, scr_h)
        self.global_settings_window.geometry(f"{w}x{h}")

    def open_autotuner_settings(self):
        """Opens a window to modify AutoTuner settings for all miners, with a scrollbar for large lists."""
        config = load_config()
        miners = config.get("miners", [])

        if not miners:
            messagebox.showwarning("No Miners Found", "Please add a miner first before modifying AutoTuner settings.")
            return

        if self.autotuner_window and tk.Toplevel.winfo_exists(self.autotuner_window):
            self.autotuner_window.lift()
            return

        self.autotuner_window = tk.Toplevel(self.root)
        self.autotuner_window.title("AutoTuner Settings")
        self.autotuner_window.geometry("1450x500")

        if platform.system() == "Windows":
            try:
                self.autotuner_window.iconbitmap(resource_path("bitaxe_icon.ico"))
            except (OSError, tk.TclError):
                pass  # Icon loading can silently fail if not found or invalid

        self.autotuner_window.config(bg="white")

        def on_close():
            self.autotuner_window.destroy()
            self.autotuner_window = None

        self.autotuner_window.protocol("WM_DELETE_WINDOW", on_close)

        tk.Label(self.autotuner_window, text="Modify AutoTuner Settings", font=("Arial", 12, "bold"), bg="white",
                 fg="black").pack(pady=10)

        # Historical profile selector for the manual Apply Best action. The live
        # optimizer always qualifies max throughput before its efficiency descent.
        goal_frame = tk.Frame(self.autotuner_window, bg="white")
        goal_frame.pack(fill=tk.X, padx=10, pady=(0, 10))
        tk.Label(goal_frame, text="Apply Best Goal:", font=("Arial", 10, "bold"), bg="white", fg="black").pack(side=tk.LEFT)
        goal_display_by_value = {"best_hashrate": "best hashrate", "sound": "sound", "efficiency": "efficiency"}
        goal_value_by_display = {v: k for k, v in goal_display_by_value.items()}
        goal_var = tk.StringVar(value=goal_display_by_value.get(config.get("autotune_goal", "best_hashrate"), "best hashrate"))
        goal_combo = ttk.Combobox(goal_frame, textvariable=goal_var, values=list(goal_value_by_display.keys()), state="readonly", width=18)
        goal_combo.pack(side=tk.LEFT, padx=8)

        container = tk.Frame(self.autotuner_window, bg="white")
        container.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)

        canvas = tk.Canvas(container, bg="white")
        scrollbar = tk.Scrollbar(container, orient="vertical", command=canvas.yview)
        horizontal_scrollbar = tk.Scrollbar(
            container, orient="horizontal", command=canvas.xview
        )
        scrollable_frame = tk.Frame(canvas, bg="white")

        scrollable_frame.bind(
            "<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )

        canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.configure(
            yscrollcommand=scrollbar.set,
            xscrollcommand=horizontal_scrollbar.set,
        )

        scrollbar.pack(side="right", fill="y")
        horizontal_scrollbar.pack(side="bottom", fill="x")
        canvas.pack(side="left", fill="both", expand=True)

        headers = [
            "Enable", "Miner", "Mode", "Min Freq", "Max Freq", "Start Freq",
            "Min Volt", "Max Volt", "Start Volt", "Max Temp", "Max Watts",
            "Max VR Temp", "Max Err (%)", "Hash Cap GH/s", "Recovery Freq",
            "Recovery Volt", "Policy Overrides (JSON)", "Actions",
        ]

        for col_idx, header in enumerate(headers):
            tk.Label(scrollable_frame, text=header, font=("Arial", 10, "bold"), bg="white", fg="black").grid(
                row=0, column=col_idx, padx=5, pady=5
            )

        settings_entries = {}
        selected_miners = {}
        clipboard = {}
        enable_checkboxes = {}
        mode_vars = {}

        def copy_row(row_idx):
            nonlocal clipboard
            clipboard = {field: settings_entries[row_idx][field].get() for field in settings_entries[row_idx]}
            clipboard["_mode"] = mode_vars[row_idx].get()

        def paste_row(row_idx):
            if not clipboard:
                messagebox.showwarning("No Data", "No row has been copied yet.")
                return

            for field, entry in settings_entries[row_idx].items():
                if field in clipboard:
                    entry.delete(0, tk.END)
                    entry.insert(0, clipboard[field])
            if "_mode" in clipboard:
                mode_vars[row_idx].set(clipboard["_mode"])

            validate_miner_settings(row_idx)

        def validate_miner_settings(row_idx):
            optional_fields = (
                "target_hashrate",
                "max_error_pct",
                "recovery_freq",
                "recovery_volt",
                "policy_overrides",
            )
            has_empty_values = any(
                entry.get() == ""
                for field, entry in settings_entries[row_idx].items()
                if field not in optional_fields
            )
            if has_empty_values:
                selected_miners[row_idx].set(False)
                enable_checkboxes[row_idx].config(state=tk.DISABLED)
            else:
                enable_checkboxes[row_idx].config(state=tk.NORMAL)

        for row_idx, miner in enumerate(miners, start=1):
            var = tk.BooleanVar(value=miner.get("enabled", False))
            chk = tk.Checkbutton(scrollable_frame, variable=var, bg="white", fg="black", selectcolor="white",
                                 activebackground="white", activeforeground="black")
            chk.grid(row=row_idx, column=0, padx=5, pady=5)
            selected_miners[row_idx] = var
            enable_checkboxes[row_idx] = chk

            mac_disp = _normalize_mac(miner.get("mac", ""))
            label_text = f"{miner.get('nickname')} ({miner.get('ip')})" + (f" [{mac_disp}]" if mac_disp else "")
            tk.Label(scrollable_frame, text=label_text, bg="white", fg="black",
                     font=("Arial", 10)).grid(row=row_idx, column=1, padx=5, pady=5, sticky="w")

            mode_var = tk.StringVar(value=miner.get("mode", "observe"))
            mode_combo = ttk.Combobox(
                scrollable_frame,
                textvariable=mode_var,
                values=("observe", "commission", "active"),
                state="readonly",
                width=11,
            )
            mode_combo.grid(row=row_idx, column=2, padx=5, pady=5)
            mode_vars[row_idx] = mode_var

            fields = ["min_freq", "max_freq", "start_freq", "min_volt", "max_volt",
                      "start_volt", "max_temp", "max_watts", "max_vr_temp", "max_error_pct", "target_hashrate",
                      "recovery_freq", "recovery_volt"]

            miner_settings = {}

            for col_idx, field in enumerate(fields, start=3):
                entry = tk.Entry(scrollable_frame, bg="white", fg="black", insertbackground="black", width=10)
                entry.insert(0, miner.get(field, ""))
                entry.grid(row=row_idx, column=col_idx, padx=5, pady=5)
                miner_settings[field] = entry
                entry.bind("<KeyRelease>", lambda event, idx=row_idx: validate_miner_settings(idx))

            policy_entry = tk.Entry(
                scrollable_frame,
                bg="white",
                fg="black",
                insertbackground="black",
                width=38,
            )
            policy_entry.insert(
                0,
                json.dumps(miner.get("policy_overrides") or {}, sort_keys=True),
            )
            policy_entry.grid(
                row=row_idx,
                column=len(fields) + 3,
                padx=5,
                pady=5,
            )
            miner_settings["policy_overrides"] = policy_entry
            settings_entries[row_idx] = miner_settings

            copy_button = tk.Button(scrollable_frame, text="Copy", font=("Arial", 8), width=10,
                                    command=lambda idx=row_idx: copy_row(idx))
            paste_button = tk.Button(scrollable_frame, text="Paste", font=("Arial", 8), width=10,
                                     command=lambda idx=row_idx: paste_row(idx))

            copy_button.grid(row=row_idx, column=len(fields) + 4, padx=2, pady=5)
            paste_button.grid(row=row_idx, column=len(fields) + 5, padx=2, pady=5)

            validate_miner_settings(row_idx)

        def save_autotuner_settings():
            if self.running or is_autotuning_active():
                messagebox.showwarning(
                    "Autotuner Running", "Stop autotuning before changing miner settings."
                )
                return
            # Save global AutoTuner goal selection
            config["autotune_goal"] = goal_value_by_display.get(goal_var.get(), "best_hashrate")

            for idx, miner in enumerate(config["miners"], start=1):
                if idx in settings_entries:
                    for field, entry in settings_entries[idx].items():
                        raw_val = entry.get().strip() if entry.get() is not None else ""
                        if field == "policy_overrides":
                            try:
                                miner[field] = json.loads(raw_val or "{}")
                            except json.JSONDecodeError as exc:
                                messagebox.showerror(
                                    "Invalid Policy Overrides",
                                    f"{miner.get('nickname') or miner.get('ip')}: {exc}",
                                )
                                return
                        elif raw_val == "":
                            miner[field] = ""
                        elif field in ("target_hashrate", "max_error_pct"):
                            try:
                                miner[field] = float(raw_val)
                            except ValueError:
                                miner[field] = ""
                        else:
                            try:
                                miner[field] = int(raw_val)
                            except ValueError:
                                miner[field] = ""
                    miner["mode"] = mode_vars[idx].get()
                miner["enabled"] = selected_miners[idx].get()

            try:
                goal_update = validate_global_settings({
                    "autotune_goal": config["autotune_goal"]
                })
                validated_miners = validate_miners(config["miners"])
                mutate_config(
                    lambda current: current.update({
                        **goal_update,
                        "miners": validated_miners,
                    })
                )
            except ValueError as exc:
                messagebox.showerror("Invalid AutoTuner Settings", str(exc))
                return
            self.log_message("Updated AutoTuner settings for all miners.", "success")
            messagebox.showinfo("Settings Saved", "AutoTuner settings have been successfully saved!")
            self.autotuner_window.destroy()

        tk.Button(self.autotuner_window, text="Save", font=("Arial", 10), width=10, bg="gold",
                  command=save_autotuner_settings).pack(pady=10)

    def save_settings(self):
        """Saves all miner tuning settings and miner details to config.json."""
        if self.running or is_autotuning_active():
            messagebox.showwarning(
                "Autotuner Running", "Stop autotuning before changing miner settings."
            )
            return
        config = load_config()  # Load existing config
        existing_miners = config.get("miners", [])

        updated_miners = []

        # Get current values from the UI and update config.json
        for item in self.tree.get_children():
            values = self.tree.item(item, "values")
            nickname = values[0]
            miner_type = values[1]
            ip = values[2]
            mac = _normalize_mac(values[3]) if len(values) > 3 else ""
            miner_id = mac or ip

            # Retrieve tuning settings from stored config
            miner_defaults = get_miner_defaults(miner_id)

            # Preserve 'enabled' flag from existing config
            matching_existing = next((m for m in existing_miners if (_normalize_mac(m.get("mac")) == mac and mac) or (not mac and m.get("ip") == ip)), {})
            enabled = matching_existing.get("enabled", False)

            updated_miner = {
                "nickname": nickname,
                "type": miner_type,
                "ip": ip,
                "mac": mac,
                "min_freq": miner_defaults.get("min_freq", ""),
                "max_freq": miner_defaults.get("max_freq", ""),
                "start_freq": miner_defaults.get("start_freq", ""),
                "min_volt": miner_defaults.get("min_volt", ""),
                "max_volt": miner_defaults.get("max_volt", ""),
                "start_volt": miner_defaults.get("start_volt", ""),
                "max_temp": miner_defaults.get("max_temp", ""),
                "max_watts": miner_defaults.get("max_watts", ""),
                "max_vr_temp": miner_defaults.get("max_vr_temp", ""),
                "max_error_pct": miner_defaults.get("max_error_pct", DEFAULT_MAX_ERROR_PCT),
                "target_hashrate": miner_defaults.get("target_hashrate", ""),
                "recovery_freq": miner_defaults.get("recovery_freq", ""),
                "recovery_volt": miner_defaults.get("recovery_volt", ""),
                "enabled": enabled
            }

            updated_miners.append(updated_miner)

        try:
            updated_miners = validate_miners(updated_miners)
            mutate_config(lambda current: current.update({"miners": updated_miners}))
        except ValueError as exc:
            messagebox.showerror("Invalid Miner Settings", str(exc))
            return

        self.log_message("Tuning & miner settings have been saved to config.json.", "success")
        messagebox.showinfo("Settings Saved", "All miner settings have been successfully saved!")

    def apply_best_settings(self):
        """Apply best settings from each miner's log file based on the current autotune goal.

        Notes:
          - Uses per-miner MAC-keyed CSV logs
          - Filters out telemetry outliers
          - Applies settings via the miner API
          - Updates start_freq/start_volt in config.json

        If autotuning is running, it may override these settings unless stopped.
        """
        if self.running or is_autotuning_active():
            messagebox.showwarning(
                "Autotuner Running", "Stop autotuning before applying a saved profile."
            )
            return
        if self._apply_best_in_progress or is_apply_best_active():
            messagebox.showinfo("Already Running", "A saved profile is already being applied.")
            return
        self._apply_best_in_progress = True
        self.apply_best_button.config(state=tk.DISABLED)

        # Run in background so UI stays responsive
        def _task():
            try:
                result = apply_best_settings_for_all(self.log_message)
                applied = result.get('applied', [])
                skipped = result.get('skipped', [])
                self.log_message(f'Apply-best complete: applied to {len(applied)} miner(s), skipped {len(skipped)}.', 'success')
            except Exception as e:
                self.log_message(f'Apply-best failed: {e}', 'error')
            finally:
                self._apply_best_in_progress = False
                try:
                    self.root.after(
                        0, lambda: self.apply_best_button.config(state=tk.NORMAL)
                    )
                except tk.TclError:
                    pass

        threading.Thread(target=_task, daemon=True).start()

    def toggle_fullscreen(self, event=None):
        """Toggle full-screen mode."""
        self.root.attributes("-fullscreen", not self.root.attributes("-fullscreen"))

    def exit_fullscreen(self, event=None):
        """Exit full-screen mode."""
        self.root.attributes("-fullscreen", False)

    def start_autotuning(self):
        """Starts autotuning miners using the latest saved AutoTuner settings."""
        if self._apply_best_in_progress or is_apply_best_active():
            messagebox.showwarning(
                "Saved Profile Running", "Wait for the saved profile operation to finish."
            )
            return
        if self.running or any(thread.is_alive() for thread in self.threads) or is_autotuning_active():
            messagebox.showwarning("Already Running", "An autotuning session is already running.")
            return

        config = load_config()  # Reload latest settings including updated monitor_interval
        interval = config.get("monitor_interval", 5)  # Refresh it here just once

        self.log_message("Checking AutoTuner settings before starting...", "info")

        active_miners = [m for m in config.get("miners", []) if m.get("enabled", False)]

        if not active_miners:
            self.log_message("No miners are enabled for AutoTuning. Please enable at least one miner.", "error")
            messagebox.showwarning("No Miners Enabled",
                                   "No miners are enabled for AutoTuning. Please enable at least one miner in settings.")
            return

        try:
            normalized_miners = [
                miner
                for miner in validate_miners(config.get("miners", []))
                if miner.get("enabled")
            ]
        except ValueError as exc:
            error_message = f"Invalid AutoTuner configuration: {exc}"
            self.log_message(error_message, "error")
            messagebox.showerror("Invalid AutoTuner Settings", error_message)
            return

        self.running = True
        self.threads.clear()
        self.stop_event = threading.Event()
        self.start_button.config(text="Autotuner Running", state=tk.DISABLED, bg="light green")
        self.log_message("Starting autotuning for selected miners...", "success")

        for miner in normalized_miners:
            ip, bitaxe_type = miner["ip"], miner.get("type", "Unknown")

            min_freq = miner.get("min_freq", 0)
            max_freq = miner.get("max_freq", 0)
            min_volt = miner.get("min_volt", 0)
            max_volt = miner.get("max_volt", 0)
            max_temp = miner.get("max_temp", 0)
            max_watts = miner.get("max_watts", 0)
            max_vr_temp = miner.get("max_vr_temp", 0)
            interval = config.get("monitor_interval", 10)  # Global setting

            # Pass settings dynamically to `monitor_and_adjust`
            start_freq = miner.get("start_freq", "")
            start_volt = miner.get("start_volt", "")

            thread = threading.Thread(
                target=monitor_and_adjust,
                args=(ip, bitaxe_type, interval, self.log_message,
                      min_freq, max_freq, min_volt, max_volt,
                      max_temp, max_watts, start_freq, start_volt, max_vr_temp,
                      miner.get("mac"), miner.get("nickname"), self.stop_event),
                daemon=True,
            )

            thread.start()
            self.threads.append(thread)

        # Ensure UI updates based on monitor interval
        self.update_miner_display(interval)

    def stop_autotuning(self):
        """Stops all autotuning processes."""
        self.running = False
        if self.stop_event is not None:
            self.stop_event.set()
        stop_autotuning()
        if self._display_after_id is not None:
            try:
                self.root.after_cancel(self._display_after_id)
            except tk.TclError:
                pass
            self._display_after_id = None

        self.start_button.config(text="Start Autotuner", state=tk.NORMAL, bg="gold")

        self.log_message("Stopping autotuning...", "warning")

    def show_tree_menu(self, event):
        """Displays the right-click menu when a miner is selected."""
        selected_item = self.tree.identify_row(event.y)
        if selected_item:
            self.tree.selection_set(selected_item)  # Select miner
            self.tree_menu.post(event.x_root, event.y_root)  # Show right-click menu

    def update_miner_display(self, interval=None):
        """Refresh miner status without blocking Tk's event loop on HTTP calls."""
        self._display_after_id = None
        if not self.running:
            return

        config = load_config()
        try:
            interval = max(1, int(config.get("monitor_interval", 5)))
        except (TypeError, ValueError):
            interval = 5
        self._display_after_id = self.root.after(
            interval * 1000, self.update_miner_display, interval
        )

        if self._display_refresh_in_progress:
            return

        miner_by_id = {}
        for miner in config.get("miners", []):
            mac = _normalize_mac(miner.get("mac"))
            if mac:
                miner_by_id[mac] = miner
            if miner.get("ip"):
                miner_by_id.setdefault(miner["ip"], miner)

        snapshot = []
        for miner_id in self.tree_items_by_id:
            miner = miner_by_id.get(miner_id)
            if miner and miner.get("ip"):
                snapshot.append((miner_id, miner["ip"], miner.get("target_hashrate", "")))

        self._display_refresh_in_progress = True
        session_event = self.stop_event

        def worker():
            results = []
            for miner_id, ip, target in snapshot:
                results.append((miner_id, ip, target, get_system_info(ip)))

            def apply_results():
                self._display_refresh_in_progress = False
                if not self.running or self.stop_event is not session_event:
                    return
                for miner_id, _ip, target, miner_data in results:
                    item = self.tree_items_by_id.get(miner_id)
                    if not item:
                        continue
                    if isinstance(miner_data, str):
                        self.log_message(miner_data, "error")
                        continue
                    try:
                        hash_text = f"{float(miner_data.get('hashRate', 0)):.2f} GH/s"
                        power_text = f"{float(miner_data.get('power', 0)):.2f} W"
                    except (TypeError, ValueError):
                        hash_text = power_text = "-"
                    updated_values = list(self.tree.item(item, "values"))
                    updated_values[4] = miner_data.get("frequency", "-")
                    updated_values[5] = miner_data.get("coreVoltageActual", miner_data.get("coreVoltage", "-"))
                    updated_values[6] = f"{miner_data.get('temp', '-')}°C"
                    updated_values[7] = f"{miner_data.get('vrTemp', '-')}°C"
                    updated_values[8] = hash_text
                    updated_values[9] = power_text
                    if len(updated_values) > 10:
                        updated_values[10] = (
                            f"{target} GH/s" if target not in (None, "", "-") else "-"
                        )
                    self.tree.item(item, values=updated_values)

            try:
                self.root.after(0, apply_results)
            except tk.TclError:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def log_message(self, message, level="info"):
        """Logs messages to the UI, ensuring updates run on the main thread."""
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        message = f"[{timestamp}] {message}"
    
        def _update_log():
            if not self.root.winfo_exists():  # Check if window is still open
                return

            colors = {"success": "green", "warning": "orange", "error": "red", "info": "black"}
            self.log_output.insert(tk.END, message + "\n", level)
            self.log_output.tag_config(level, foreground=colors.get(level, "black"))
            self.log_output.yview(tk.END)
    
        # Ensure Tkinter UI updates run on the main thread
        if self.root.winfo_exists():  # Prevent calls after window is closed
            self.root.after(0, _update_log)

    def daily_reset_watcher(self):
        while not self._shutdown_event.is_set():
            try:
                config = load_config()
                if config.get("daily_reset_enabled", False):
                    now = datetime.now().strftime("%H:%M")
                    if now == config.get("daily_reset_time", "03:00"):
                        if is_autotuning_active() or is_apply_best_active():
                            self.log_message(
                                "Daily reset skipped because tuning/profile application "
                                "is active. No miner was interrupted.",
                                "warning",
                            )
                        else:
                            self.log_message("Daily reset triggered. Restarting all miners...", "warning")
                            for miner in get_miners():
                                ip = miner.get("ip")
                                if ip:
                                    self.log_message(restart_bitaxe(ip), "warning")
                        self._shutdown_event.wait(60)
            except Exception as exc:
                self.log_message(f"Daily reset watcher error: {exc}", "error")
            self._shutdown_event.wait(10)

    def _on_close(self):
        """Stop background work before destroying the Tk application."""
        self.running = False
        self._shutdown_event.set()
        if self.stop_event is not None:
            self.stop_event.set()
        stop_autotuning()
        if self._display_after_id is not None:
            try:
                self.root.after_cancel(self._display_after_id)
            except tk.TclError:
                pass
        self.root.destroy()

    def restart_selected_miner(self):
        """Restarts the selected miner via API."""
        selected_item = self.tree.selection()
        if not selected_item:
            messagebox.showwarning("No Selection", "Please select a miner to restart.")
            return

        values = self.tree.item(selected_item, "values")
        ip = values[2]
        self.log_message(f"Restarting miner at {ip}...", "warning")

        def worker():
            msg = restart_bitaxe(ip, operator=True)

            def report():
                failed = "Error" in msg
                self.log_message(msg, "error" if failed else "warning")
                if failed:
                    messagebox.showerror("Restart Failed", msg)
                else:
                    messagebox.showinfo("Restart Triggered", msg)

            try:
                self.root.after(0, report)
            except tk.TclError:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def clear_selected_recovery(self):
        """Clear recovery lockout/quarantine after an explicit confirmation."""
        selected_item = self.tree.selection()
        if not selected_item:
            messagebox.showwarning("No Selection", "Please select a miner first.")
            return
        values = self.tree.item(selected_item, "values")
        ip = values[2]
        if not messagebox.askyesno(
            "Clear Recovery Lockout",
            "This allows the tuner to leave its safe hold and eventually revisit "
            "higher settings. Clear it only after reviewing the crash and cooling/"
            "power conditions. Continue?",
        ):
            return
        try:
            message = clear_recovery_state(ip)
        except (OSError, RuntimeError, ValueError) as exc:
            messagebox.showerror("Recovery Reset Failed", str(exc))
            return
        self.log_message(message, "warning")
        messagebox.showinfo("Recovery State Cleared", message)

    def run(self):
        """Runs the Tkinter event loop."""
        self.root.mainloop()


if __name__ == "__main__":
    try:
        app = BitaxeAutotuningApp()
        app.run()
    except KeyboardInterrupt:
        print("Program interrupted and exiting cleanly...")
