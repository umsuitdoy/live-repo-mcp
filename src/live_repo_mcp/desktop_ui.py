"""Tkinter launcher for a single scoped OAuth 2.1 LiveRepoMCP Desktop session."""

import tkinter as tk
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Thread
from tkinter import filedialog, ttk

from pydantic import ValidationError

from live_repo_mcp.desktop_config import (
    DesktopSettings,
    generate_client_id,
    generate_client_secret,
    generate_owner_passcode,
    load_settings,
    normalize_domain,
    save_settings,
)
from live_repo_mcp.desktop_runtime import (
    SessionController,
    SessionStatus,
    desktop_data_dir,
)
from live_repo_mcp.tunnel import MCP_PATH

_FIELDS = (
    ("project_root", "Repository root"),
    ("domain", "ngrok domain"),
    ("port", "Local port"),
    ("oauth_client_id", "OAuth Client ID"),
    ("oauth_client_secret", "OAuth Client Secret"),
    ("owner_passcode", "Owner Passcode"),
)
_COPYABLE_FIELDS = {
    "oauth_client_id": "OAuth Client ID",
    "oauth_client_secret": "OAuth Client Secret",
    "owner_passcode": "Owner Passcode",
}
_SECRET_FIELDS = ("oauth_client_secret", "owner_passcode")
_STATE_LABELS = {
    "stopped": "Stopped",
    "starting": "Starting",
    "online": "Online",
    "stopping": "Stopping",
}


class DesktopWindow:
    """Own widgets and relay worker results on Tk's event loop."""

    def __init__(
        self, root: tk.Tk, controller: SessionController, settings_path: Path
    ) -> None:
        self.root = root
        self.controller = controller
        self.settings_path = settings_path
        self._form_job: Thread | None = None
        self._stop_job: Thread | None = None
        self._cancel = Event()
        self._closing = False
        self._messages: SimpleQueue[tuple[str, str]] = SimpleQueue()
        self._saved_values: dict[str, object] = {}
        self._operation_error = ""
        self._pending_auth_clear = False

        settings = load_settings(settings_path)
        initial_allow_write = False
        self._allowed_redirect_uris: list[str] | None = None
        if settings is not None:
            initial_allow_write = settings.allow_write
            self._allowed_redirect_uris = list(settings.allowed_redirect_uris)
            self._saved_values = {
                "project_root": str(settings.project_root),
                "domain": settings.domain,
                "port": str(settings.port),
                "oauth_client_id": settings.oauth_client_id,
                "oauth_client_secret": settings.oauth_client_secret.get_secret_value(),
                "owner_passcode": settings.owner_passcode.get_secret_value(),
                "allow_write": settings.allow_write,
            }
        defaults = {
            "port": "8000",
            "oauth_client_id": generate_client_id(),
            "oauth_client_secret": generate_client_secret(),
            "owner_passcode": generate_owner_passcode(),
            **{k: str(v) for k, v in self._saved_values.items() if k != "allow_write"},
        }
        self._initial_secret = defaults["oauth_client_secret"]
        self._initial_passcode = defaults["owner_passcode"]
        self.fields = {
            name: tk.StringVar(root, value=defaults.get(name, ""))
            for name, _ in _FIELDS
        }
        self.field_errors = {name: tk.StringVar(root) for name, _ in _FIELDS}
        self.url = tk.StringVar(root)
        self.visible = tk.BooleanVar(root, value=False)
        self.allow_write = tk.BooleanVar(root, value=initial_allow_write)
        self.write_badge = tk.StringVar(root)
        self.notice = tk.StringVar(root)
        self.rotation_notice = tk.StringVar(root)
        self.error = tk.StringVar(root)
        self.server_status = tk.StringVar(root)
        self.tunnel_status = tk.StringVar(root)
        self._session_entries: list[ttk.Entry] = []
        self._session_buttons: list[ttk.Button] = []
        self._session_fields: list[ttk.Widget] = []
        self._secret_entries: dict[str, ttk.Entry] = {}
        self._copy_buttons: dict[str, ttk.Button] = {}

        root.title("LiveRepoMCP Desktop")
        root.minsize(650, 480)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._build_form()
        for name, variable in self.fields.items():
            variable.trace_add(
                "write", lambda *_, field=name: self._field_changed(field)
            )
        self._refresh_url()
        self._refresh_copy_buttons()
        self._refresh_write_badge()
        self._poll()

    def _build_form(self) -> None:
        panel = ttk.Frame(self.root, padding=16)
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(1, weight=1)

        for index, (name, label) in enumerate(_FIELDS):
            row = index * 2
            ttk.Label(panel, text=label).grid(
                row=row, column=0, sticky="w", padx=(0, 12)
            )
            entry = ttk.Entry(panel, textvariable=self.fields[name], width=46)
            entry.grid(row=row, column=1, sticky="ew")
            self._session_entries.append(entry)
            self._session_fields.append(entry)
            ttk.Label(
                panel,
                textvariable=self.field_errors[name],
                foreground="#a02222",
                wraplength=460,
            ).grid(row=row + 1, column=1, columnspan=2, sticky="w", pady=(0, 4))
            if name in _SECRET_FIELDS:
                entry.configure(show="*")
                self._secret_entries[name] = entry
            if name in _COPYABLE_FIELDS:
                copy_btn = ttk.Button(
                    panel,
                    text="Copy",
                    command=lambda f=name, lbl=label: self._copy_field(f, lbl),
                )
                copy_btn.grid(row=row, column=2, padx=(8, 0), sticky="ew")
                self._copy_buttons[name] = copy_btn

        browse = ttk.Button(panel, text="Browse…", command=self._choose_directory)
        browse.grid(row=0, column=2, padx=(8, 0), sticky="ew")
        self._session_buttons.append(browse)
        self._session_fields.append(browse)

        secret_controls = ttk.Frame(panel)
        secret_controls.grid(row=12, column=1, columnspan=2, sticky="w", pady=(0, 6))
        ttk.Checkbutton(
            secret_controls,
            text="Show OAuth secrets",
            variable=self.visible,
            command=self._toggle_visibility,
        ).pack(side="left")
        rotate = ttk.Button(
            secret_controls, text="Rotate OAuth", command=self._rotate_oauth
        )
        rotate.pack(side="left", padx=(12, 0))
        self._session_buttons.append(rotate)
        self._session_fields.append(rotate)

        ttk.Label(panel, text="MCP URL").grid(row=13, column=0, sticky="w")
        self._url_entry = ttk.Entry(panel, textvariable=self.url, state="readonly")
        self._url_entry.grid(row=13, column=1, sticky="ew")
        self._copy_button = ttk.Button(panel, text="Copy URL", command=self._copy_url)
        self._copy_button.grid(row=13, column=2, padx=(8, 0), sticky="ew")

        ttk.Label(panel, text="Write Access").grid(
            row=14, column=0, sticky="w", pady=(8, 0)
        )
        write_box = ttk.Frame(panel)
        write_box.grid(row=14, column=1, columnspan=2, sticky="w", pady=(8, 0))
        # Hot Toggle stays enabled even while the session is Online.
        self._write_toggle = ttk.Checkbutton(
            write_box,
            text="Allow Write (apply_edits)",
            variable=self.allow_write,
            command=self._toggle_write_mode,
        )
        self._write_toggle.pack(side="left")
        self._write_badge_label = ttk.Label(write_box, textvariable=self.write_badge)
        self._write_badge_label.pack(side="left", padx=(12, 0))

        ttk.Label(panel, textvariable=self.rotation_notice, wraplength=460).grid(
            row=15, column=1, columnspan=2, sticky="w", pady=(4, 0)
        )
        ttk.Label(panel, textvariable=self.notice).grid(row=16, column=1, sticky="w")

        actions = ttk.Frame(panel)
        actions.grid(row=17, column=1, columnspan=2, sticky="w", pady=(8, 12))
        self._start_button = ttk.Button(actions, text="Start", command=self.start)
        self._start_button.pack(side="left")
        self._stop_button = ttk.Button(actions, text="Stop", command=self.stop)
        self._stop_button.pack(side="left", padx=(8, 0))

        ttk.Label(panel, text="MCP Server").grid(row=18, column=0, sticky="w")
        ttk.Label(panel, textvariable=self.server_status).grid(
            row=18, column=1, sticky="w"
        )
        ttk.Label(panel, text="ngrok Tunnel").grid(row=19, column=0, sticky="w")
        ttk.Label(panel, textvariable=self.tunnel_status).grid(
            row=19, column=1, sticky="w"
        )
        ttk.Label(
            panel, textvariable=self.error, foreground="#a02222", wraplength=560
        ).grid(row=20, column=0, columnspan=3, sticky="w", pady=(6, 0))

    def _choose_directory(self) -> None:
        directory = filedialog.askdirectory(
            parent=self.root,
            title="Select Git repository root",
            mustexist=True,
            initialdir=self.fields["project_root"].get() or str(Path.home()),
        )
        if directory:
            self.fields["project_root"].set(directory)

    def _rotate_oauth(self) -> None:
        self.fields["oauth_client_secret"].set(generate_client_secret())
        self.fields["owner_passcode"].set(generate_owner_passcode())
        self._pending_auth_clear = True

    def _toggle_visibility(self) -> None:
        masking = "" if self.visible.get() else "*"
        for entry in self._secret_entries.values():
            entry.configure(show=masking)

    def _refresh_write_badge(self) -> None:
        if self.allow_write.get():
            self.write_badge.set("ON — AI can edit repository files")
            self._write_badge_label.configure(foreground="#b45309")
        else:
            self.write_badge.set("OFF — Read-only (apply_edits locked)")
            self._write_badge_label.configure(foreground="#4b5563")

    def _toggle_write_mode(self) -> None:
        enabled = bool(self.allow_write.get())
        self._refresh_write_badge()
        try:
            self.controller.set_write_enabled(enabled)
        except OSError:
            self._operation_error = "Could not update the live write toggle."
        existing = load_settings(self.settings_path)
        if existing is not None:
            try:
                updated = existing.model_copy(update={"allow_write": enabled})
                save_settings(self.settings_path, updated)
                self._saved_values["allow_write"] = enabled
            except OSError:
                self._operation_error = "Could not save write toggle preference."

    def _field_changed(self, name: str) -> None:
        self.field_errors[name].set("")
        self.notice.set("")
        if name in {"domain", "oauth_client_secret", "owner_passcode"}:
            self._refresh_url()
        if name in _COPYABLE_FIELDS:
            self._refresh_copy_buttons()

    def _refresh_copy_buttons(self) -> None:
        for name, button in self._copy_buttons.items():
            has_value = bool(self.fields[name].get().strip())
            button.configure(state="normal" if has_value else "disabled")

    def _copy_field(self, field_name: str, label: str) -> None:
        value = self.fields[field_name].get().strip()
        if value:
            self.root.clipboard_clear()
            self.root.clipboard_append(value)
            self.root.update_idletasks()
            self.notice.set(f"Copied {label}.")

    def _refresh_url(self) -> None:
        try:
            domain = normalize_domain(self.fields["domain"].get())
            url = f"https://{domain}{MCP_PATH}"
        except ValueError:
            url = ""
        self.url.set(url)
        self._copy_button.configure(state="normal" if url else "disabled")
        rotated = (
            self.fields["oauth_client_secret"].get() != self._initial_secret
            or self.fields["owner_passcode"].get() != self._initial_passcode
        )
        self.rotation_notice.set(
            "Starting with rotated OAuth credentials revokes previous tokens. Re-authorize your Custom App."
            if rotated
            else ""
        )

    def _copy_url(self) -> None:
        url = self.url.get()
        if url:
            self.root.clipboard_clear()
            self.root.clipboard_append(url)
            self.root.update_idletasks()
            self.notice.set("Copied MCP URL.")

    def _values(self) -> dict[str, object]:
        values: dict[str, object] = {
            name: variable.get() for name, variable in self.fields.items()
        }
        values["allow_write"] = bool(self.allow_write.get())
        if self._allowed_redirect_uris is not None:
            values["allowed_redirect_uris"] = list(self._allowed_redirect_uris)
        return values

    def _run_form(
        self, values: dict[str, object], *, launch: bool, clear_auth: bool
    ) -> None:
        try:
            settings = DesktopSettings.model_validate(values)
        except ValidationError as exc:
            for issue in exc.errors(
                include_input=False, include_context=False, include_url=False
            ):
                field_name = str(issue["loc"][0])
                self._messages.put((field_name, issue["msg"]))
            return
        except OSError:
            self._messages.put(("project_root", "Could not read the selected directory."))
            return
        if launch and self._cancel.is_set():
            return
        try:
            save_settings(self.settings_path, settings)
        except OSError:
            self._messages.put(("error", "Could not save LiveRepoMCP Desktop settings."))
            return
        self._saved_values = {
            k: v for k, v in values.items() if k != "allowed_redirect_uris"
        }
        if launch and not self._cancel.is_set():
            try:
                if clear_auth:
                    self.controller.clear_auth_state()
                self.controller.start(settings)
                self._messages.put(("__auth_applied__", ""))
            except Exception:  # noqa: BLE001 - keep unexpected worker details out of UI logs
                self._messages.put(("error", "Could not start the LiveRepoMCP session."))

    def _launch_form(
        self, values: dict[str, object], *, launch: bool, clear_auth: bool = False
    ) -> None:
        self._form_job = Thread(
            target=self._run_form,
            args=(values,),
            kwargs={"launch": launch, "clear_auth": clear_auth},
        )
        self._form_job.start()

    def _stop_session(self) -> None:
        try:
            self.controller.stop()
        except Exception:  # noqa: BLE001 - keep unexpected worker details out of UI logs
            self._messages.put(
                ("error", "Could not stop the LiveRepoMCP session. Please try again.")
            )

    def start(self) -> None:
        if (
            self._closing
            or self._cancel.is_set()
            or self._busy(self.controller.status())
        ):
            return
        for issue in self.field_errors.values():
            issue.set("")
        self._operation_error = ""
        values = self._values()
        if not str(values["project_root"]).strip():
            self.field_errors["project_root"].set(
                "Select a Git repository root before starting."
            )
            return
        clear_auth = self._pending_auth_clear
        self._pending_auth_clear = False
        self._launch_form(values, launch=True, clear_auth=clear_auth)
        self._render(self.controller.status())

    def stop(self) -> None:
        self._cancel.set()
        self._render(self.controller.status())

    def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        values = self._values()
        comparable = {k: v for k, v in values.items() if k != "allowed_redirect_uris"}
        if (
            not self._busy(self.controller.status())
            and comparable != self._saved_values
            and str(values["project_root"]).strip()
            and self.url.get()
        ):
            self._launch_form(values, launch=False)
        self.stop()

    @staticmethod
    def _active(status: SessionStatus) -> bool:
        return status.server != "stopped" or status.tunnel != "stopped"

    def _form_running(self) -> bool:
        return self._form_job is not None and self._form_job.is_alive()

    def _busy(self, status: SessionStatus) -> bool:
        return self._form_running() or self._active(status)

    def _redact(self, message: str) -> str:
        for field_name in _SECRET_FIELDS:
            secret = self.fields[field_name].get()
            if secret:
                message = message.replace(secret, "[secret redacted]")
        return message

    def _poll(self) -> None:
        while True:
            try:
                field, message = self._messages.get_nowait()
            except Empty:
                break
            if field == "__auth_applied__":
                self._initial_secret = self.fields["oauth_client_secret"].get()
                self._initial_passcode = self.fields["owner_passcode"].get()
                self._refresh_url()
            elif field in self.field_errors:
                self.field_errors[field].set(self._redact(message))
            else:
                self._operation_error = self._redact(message)

        status = self.controller.status()
        form_running = self._form_running()
        if self._cancel.is_set():
            if self._stop_job is None and (not form_running or self._active(status)):
                self._stop_job = Thread(target=self._stop_session)
                self._stop_job.start()
            if (
                self._stop_job is not None
                and not self._stop_job.is_alive()
                and not form_running
            ):
                self._stop_job = None
                self._cancel.clear()
                status = self.controller.status()
                if self._closing and not self._active(status):
                    self.root.destroy()
                    return
                self._closing = False

        self._render(status)
        self.root.after(100, self._poll)

    def _render(self, status: SessionStatus) -> None:
        busy = self._busy(status)
        stopping = self._cancel.is_set()
        locked = busy or stopping or self._closing
        entry_state = "readonly" if locked else "normal"
        button_state = "disabled" if locked else "normal"
        for entry in self._session_entries:
            entry.configure(state=entry_state)
        for button in self._session_buttons:
            button.configure(state=button_state)
        self._start_button.configure(state=button_state)
        self._stop_button.configure(
            state="normal" if busy and not stopping else "disabled"
        )
        server = status.server
        if server == "stopped" and self._form_running() and not stopping:
            server = "starting"
        self.server_status.set(_STATE_LABELS[server])
        self.tunnel_status.set(_STATE_LABELS[status.tunnel])
        self.error.set(self._redact(status.error or self._operation_error))


def main() -> None:
    """Open the desktop launcher without starting a tunnel."""
    root = tk.Tk()
    DesktopWindow(root, SessionController(), desktop_data_dir() / "settings.json")
    root.mainloop()
