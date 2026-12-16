"""Collect Earthdata sign-in directly in the desktop app."""
import threading
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from swotflow_lite.earthdata_credentials import Login
from swotflow_lite.earthdata_session import session


class SignInDialog(simpledialog.Dialog):
    def body(self, frame):
        ttk.Label(frame, text="Earthdata Login username").grid(row=0, column=0, sticky="w")
        self.user = ttk.Entry(frame, width=34)
        self.user.grid(row=0, column=1, padx=8, pady=4)
        ttk.Label(frame, text="Password").grid(row=1, column=0, sticky="w")
        self.password = ttk.Entry(frame, show="•", width=34)
        self.password.grid(row=1, column=1, padx=8, pady=4)
        self.remember = tk.BooleanVar(self, value=False)
        remember = ttk.Checkbutton(frame, text="Remember this NASA sign-in on this computer",
                                   variable=self.remember)
        remember.grid(row=2, column=0, columnspan=2, sticky="w", pady=6)
        if not session.credentials.supported:
            remember.state(["disabled"])
        if session.credentials.exists():
            ttk.Label(frame, text="A sign-in is saved. Signing in unchecked makes it session-only.").grid(
                row=3, column=0, columnspan=2, sticky="w")
            ttk.Button(frame, text="Forget saved NASA sign-in", command=self.forget).grid(
                row=4, column=0, columnspan=2, sticky="w", pady=4)
        return self.user

    def forget(self):
        self.result = ("forget", None, False)
        self.cancel()

    def validate(self):
        if self.user.get().strip() and self.password.get():
            return True
        messagebox.showinfo("NASA sign-in", "Enter your Earthdata username and password.", parent=self)
        return False

    def apply(self):
        self.result = ("sign_in", Login(self.user.get().strip(), self.password.get()), self.remember.get())


def prompt(app):
    dialog = SignInDialog(app.root, title="NASA Earthdata sign-in")
    if dialog.result is None:
        return
    action, login, remember = dialog.result
    app.nasa_button.state(["disabled"])

    def finish(result):
        ok, message = result
        app.nasa_button.state(["!disabled"])
        app.emit(message)
        if not app.busy:
            app.status.set(message)
        if not ok:
            messagebox.showerror("NASA sign-in", message, parent=app.root)

    def check():
        try:
            if action == "forget":
                session.forget()
                message = "Saved NASA sign-in removed from this computer. An active session can finish."
            else:
                session.sign_in(login, remember)
                message = ("NASA sign-in succeeded and is saved for your user account on this computer."
                           if remember else "NASA sign-in succeeded for this session.")
            result = True, message
        except Exception as error:
            result = False, str(error)
        app.events.put(("ui_result", (finish, result)))

    threading.Thread(target=check, name="lite-nasa-sign-in", daemon=True).start()
