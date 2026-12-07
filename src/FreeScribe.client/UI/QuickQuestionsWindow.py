"""Quick questions for the chatbot: the list the user can edit, where it is saved, and the editor window."""
import json
import os
import tkinter as tk
from tkinter import messagebox

from utils.file_utils import get_resource_path

QUICK_QUESTIONS_FILE = "quick_questions.json"

# (menu label, question put in the chat input box)
DEFAULT_QUICK_QUESTIONS = [
    ("Guidelines", "What are the guideline recommendations for this patient?"),
    ("RCTs", "What are the randomized controlled trials that fit this patient?"),
    ("Guidelines + RCTs",
     "What are the guideline recommendations and the randomized controlled trials that fit this patient?"),
]


def _path(path=None):
    return path or get_resource_path(QUICK_QUESTIONS_FILE)


def clean_quick_questions(items):
    """Keeps (label, question) pairs with both parts filled in, trimmed."""
    out = []
    for item in items or []:
        try:
            label, question = item
        except (TypeError, ValueError):
            continue
        label, question = str(label).strip(), str(question).strip()
        if label and question:
            out.append((label, question))
    return out


def load_quick_questions(path=None):
    """The saved list, or the defaults when nothing has been saved (or the file can't be read)."""
    path = _path(path)
    if not os.path.exists(path):
        return list(DEFAULT_QUICK_QUESTIONS)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return clean_quick_questions((d.get("label"), d.get("question")) for d in data)
    except Exception as e:
        print(f"Failed to read quick questions from {path}: {e}")
        return list(DEFAULT_QUICK_QUESTIONS)


def save_quick_questions(items, path=None):
    items = clean_quick_questions(items)
    with open(_path(path), "w", encoding="utf-8") as f:
        json.dump([{"label": l, "question": q} for l, q in items], f, indent=2, ensure_ascii=False)
    return items


class QuickQuestionsWindow:
    """Add, delete, reorder and edit the quick questions. `on_saved(items)` is called after Save."""

    def __init__(self, parent, on_saved=None):
        self.on_saved = on_saved
        self.items = [list(x) for x in load_quick_questions()]
        self.current = None

        self.win = tk.Toplevel(parent)
        self.win.title("Edit Quick Questions")
        self.win.geometry("720x420")
        self.win.transient(parent)
        self.win.grid_columnconfigure(1, weight=1)
        self.win.grid_rowconfigure(0, weight=1)

        # left: the list
        left = tk.Frame(self.win)
        left.grid(row=0, column=0, sticky="ns", padx=(10, 5), pady=10)
        left.grid_rowconfigure(0, weight=1)
        self.listbox = tk.Listbox(left, width=26, exportselection=False)
        self.listbox.grid(row=0, column=0, columnspan=2, sticky="ns")
        self.listbox.bind("<<ListboxSelect>>", self._on_select)
        tk.Button(left, text="Add", command=self._add).grid(row=1, column=0, sticky="ew", pady=(6, 0))
        tk.Button(left, text="Delete", command=self._delete).grid(row=1, column=1, sticky="ew", pady=(6, 0))
        tk.Button(left, text="Move Up", command=lambda: self._move(-1)).grid(row=2, column=0, sticky="ew")
        tk.Button(left, text="Move Down", command=lambda: self._move(1)).grid(row=2, column=1, sticky="ew")

        # right: the selected item
        right = tk.Frame(self.win)
        right.grid(row=0, column=1, sticky="nsew", padx=(5, 10), pady=10)
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(3, weight=1)
        tk.Label(right, text="Label").grid(row=0, column=0, sticky="w")
        self.label_var = tk.StringVar()
        self.label_entry = tk.Entry(right, textvariable=self.label_var)
        self.label_entry.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        self.label_var.trace_add("write", lambda *_: self._store_current())
        tk.Label(right, text="Question").grid(row=2, column=0, sticky="w")
        self.question_text = tk.Text(right, height=8, wrap="word")
        self.question_text.grid(row=3, column=0, sticky="nsew")
        self.question_text.bind("<KeyRelease>", lambda e: self._store_current())

        # bottom
        bottom = tk.Frame(self.win)
        bottom.grid(row=1, column=0, columnspan=2, sticky="ew", padx=10, pady=(0, 10))
        tk.Button(bottom, text="Reset to Defaults", command=self._reset).pack(side="left")
        tk.Button(bottom, text="Cancel", width=10, command=self.win.destroy).pack(side="right")
        tk.Button(bottom, text="Save", width=10, command=self._save).pack(side="right", padx=(0, 6))

        self._refresh_list(select=0 if self.items else None)
        self.win.grab_set()

    # ── list ──────────────────────────────────────────────────────────────────
    def _refresh_list(self, select=None):
        self.listbox.delete(0, tk.END)
        for label, _ in self.items:
            self.listbox.insert(tk.END, label or "(no label)")
        self.current = None
        if select is not None and self.items:
            select = max(0, min(select, len(self.items) - 1))
            self.listbox.selection_set(select)
            self.listbox.see(select)
            self._show(select)
        else:
            self._show(None)

    def _show(self, index):
        self.current = None  # don't write into the old item while the fields change
        self.label_entry.config(state="normal")
        self.question_text.config(state="normal")
        self.label_var.set(self.items[index][0] if index is not None else "")
        self.question_text.delete("1.0", tk.END)
        if index is not None:
            self.question_text.insert("1.0", self.items[index][1])
        else:
            self.label_entry.config(state="disabled")
            self.question_text.config(state="disabled")
        self.current = index

    def _on_select(self, _event=None):
        sel = self.listbox.curselection()
        if sel:
            self._show(sel[0])

    def _store_current(self):
        i = self.current
        if i is None:
            return
        self.items[i] = [self.label_var.get(), self.question_text.get("1.0", tk.END).strip()]
        shown = self.items[i][0] or "(no label)"
        if self.listbox.get(i) != shown:
            self.listbox.delete(i)
            self.listbox.insert(i, shown)
            self.listbox.selection_set(i)

    def _add(self):
        self.items.append(["New question", ""])
        self._refresh_list(select=len(self.items) - 1)
        self.label_entry.focus_set()
        self.label_entry.select_range(0, tk.END)

    def _delete(self):
        i = self.current
        if i is None:
            return
        if not messagebox.askyesno("Delete", f"Delete \"{self.items[i][0]}\"?", parent=self.win):
            return
        del self.items[i]
        self._refresh_list(select=i)

    def _move(self, step):
        i = self.current
        if i is None or not 0 <= i + step < len(self.items):
            return
        self.items[i], self.items[i + step] = self.items[i + step], self.items[i]
        self._refresh_list(select=i + step)

    def _reset(self):
        if messagebox.askyesno("Reset", "Replace the list with the default quick questions?", parent=self.win):
            self.items = [list(x) for x in DEFAULT_QUICK_QUESTIONS]
            self._refresh_list(select=0)

    def _save(self):
        self._store_current()
        incomplete = [l or "(no label)" for l, q in self.items if not l.strip() or not q.strip()]
        if incomplete and not messagebox.askyesno(
                "Incomplete",
                "These have no label or no question and will be left out:\n\n" + "\n".join(incomplete)
                + "\n\nSave anyway?", parent=self.win):
            return
        try:
            items = save_quick_questions(self.items)
        except Exception as e:
            messagebox.showerror("Save Failed", f"Could not save the quick questions:\n{e}", parent=self.win)
            return
        if self.on_saved is not None:
            self.on_saved(items)
        self.win.destroy()
