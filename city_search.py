"""Non-blocking location suggestions for the existing Tk city field."""

import tkinter as tk
from collections import Counter, OrderedDict
from time import monotonic
from tkinter import font as tkfont
from typing import Callable


def fit_text(text: str, max_width: int, measure: Callable[[str], int]) -> str:
    """Fit a label without assuming shaped Unicode prefixes grow in width."""
    if not text or max_width <= 0:
        return ""
    if measure(text) <= max_width:
        return text
    suffix = "..."
    if measure(suffix) > max_width:
        return ""
    text = text[:-1]
    while text and measure(text + suffix) > max_width:
        text = text[:-1]
    return text + suffix


class CitySearch(tk.Frame):
    LIMIT = 5
    DEBOUNCE_MS = 300
    CACHE_LIMIT = 32
    CACHE_TTL_SECONDS = 5 * 60

    def __init__(
        self, parent, entry, variable, search_button, *, search: Callable,
        submit: Callable, dispatch: Callable, start_worker: Callable,
        font: tuple, background: str, max_query_length: int, scale: float = 1.0,
    ) -> None:
        self.scale = max(1.0, scale)
        super().__init__(parent, bg=background, bd=self._px(1), relief="solid")
        self.entry = entry
        self.variable = variable
        self.search_button = search_button
        self.search = search
        self.submit = submit
        self.dispatch = dispatch
        self.start_worker = start_worker
        self.max_query_length = max_query_length
        self.rows: list[dict] = []
        self.query = ""
        self.generation = 0
        self.inflight = False
        self.ready = False
        self.complete = False
        self.confirm_pending = False
        self.editing = False
        self.chosen_place: dict | None = None
        self.debounce_job = None
        self.focus_job = None
        self.closed = False
        self._setting_text = False
        self._query_cache: OrderedDict[str, tuple[float, list[dict]]] = OrderedDict()
        self.listbox = tk.Listbox(
            self, font=font, bg=background, fg="#EAF0FF",
            selectbackground="#2B677E", selectforeground="#FFFFFF",
            activestyle="none", exportselection=False, takefocus=False,
            highlightthickness=0, bd=0, height=self.LIMIT,
        )
        self.message = tk.Label(
            self, font=font, bg=background, fg="#B6D0DE", anchor="w",
            padx=self._px(8), pady=self._px(6),
        )
        self.row_font = tkfont.Font(self, font=font)
        self._fitted_labels_key = None
        self._fitted_labels: tuple[str, ...] = ()
        self.trace_id = variable.trace_add("write", self._changed)
        entry.bind("<Return>", self.confirm)
        entry.bind("<KP_Enter>", self.confirm)
        entry.bind("<Down>", lambda event: self._move(1))
        entry.bind("<Up>", lambda event: self._move(-1))
        entry.bind("<Escape>", self.handle_escape)
        entry.bind("<FocusOut>", self._focus_out)
        self.listbox.bind("<Button-1>", self._click)
        self.listbox.bind("<Motion>", self._hover)
        self.popup = parent.winfo_toplevel()
        self.click_binding = self.popup.bind("<Button-1>", self._outside_click, add="+")
        self.focus_binding = self.popup.bind("<FocusOut>", self._focus_out, add="+")

    def _px(self, value: int) -> int:
        return round(value * self.scale)

    def _text(self) -> str:
        return " ".join(self.variable.get().split())

    def _cancel_debounce(self) -> None:
        if self.debounce_job is not None:
            self.after_cancel(self.debounce_job)
            self.debounce_job = None

    def dismiss(self) -> None:
        self._cancel_debounce()
        self.generation += 1
        if self.chosen_place is not None:
            self.editing = False
        self.ready = False
        self.confirm_pending = False
        self.rows = []
        self.complete = False
        self.listbox.delete(0, "end")
        self.listbox.pack_forget()
        self.message.pack_forget()
        self.place_forget()

    def hide(self) -> None:
        if self.confirm_pending:
            self.message.pack_forget()
            self.place_forget()
        else:
            self.dismiss()

    def set_text(self, text: str, place: dict | None = None) -> None:
        self.dismiss()
        self.editing = False
        self._setting_text = True
        try:
            self.variable.set(text)
        finally:
            self._setting_text = False
        self.chosen_place = place

    def _changed(self, *_args) -> None:
        if self.closed or self._setting_text:
            return
        self.chosen_place = None
        self._open_suggestions()

    def _open_suggestions(self) -> None:
        self.dismiss()
        self.editing = True
        self.query = self._text()
        if not 2 <= len(self.query) <= self.max_query_length:
            return
        self._show_message("Haetaan paikkakuntia...")
        self.debounce_job = self.after(self.DEBOUNCE_MS, self._request)

    def _request(self) -> None:
        self._cancel_debounce()
        self.ready = True
        if self.closed:
            return
        cached = self._query_cache.get(self.query)
        if cached is not None:
            expires_at, rows = cached
            if monotonic() < expires_at:
                self._query_cache.move_to_end(self.query)
                self._present_results([dict(place) for place in rows], False)
                return
            del self._query_cache[self.query]
        if self.inflight:
            return
        self.inflight = True
        generation, query = self.generation, self.query

        def worker() -> None:
            try:
                rows, error = self.search(query), False
            except Exception:  # Suggestions must never interrupt the weather view.
                rows, error = [], True
            self.dispatch(lambda: self._receive(generation, rows, error))

        try:
            self.start_worker(worker)
        except RuntimeError:
            self._receive(generation, [], True)

    def _receive(self, generation: int, rows: list[dict], error: bool) -> None:
        self.inflight = False
        if self.closed:
            return
        if generation != self.generation:
            if self.ready:
                self._request()
            return
        # Cache only successful, current suggestions, never a transient outage.
        if rows and not error:
            self._query_cache[self.query] = (
                monotonic() + self.CACHE_TTL_SECONDS,
                [dict(place) for place in rows[:self.LIMIT]],
            )
            self._query_cache.move_to_end(self.query)
            if len(self._query_cache) > self.CACHE_LIMIT:
                self._query_cache.popitem(last=False)
        self._present_results(rows, error)

    def _present_results(self, rows: list[dict], error: bool) -> None:
        self.ready = False
        self.complete = True
        self.rows = rows[:self.LIMIT]
        if self.confirm_pending:
            self._submit_choice(self.query, self.rows[0] if self.rows else None)
        elif self.rows:
            self.message.pack_forget()
            self.listbox.configure(height=len(self.rows))
            self.listbox.pack(fill="both", expand=True, padx=self._px(4), pady=self._px(4))
            self.reposition()
            self._select(0)
        else:
            self._show_message("Ehdotuksia ei voitu hakea" if error else "Ei löytyviä paikkakuntia")

    def confirm(self, _event=None) -> str:
        query = self._text()
        self._finish_editing()
        if query == self.query and self.rows:
            selection = self.listbox.curselection()
            place = self.rows[selection[0] if selection else 0]
        elif self.chosen_place is not None:
            place = self.chosen_place
        elif 2 <= len(query) <= self.max_query_length and not (query == self.query and self.complete):
            if query != self.query:
                self.dismiss()
                self.query = query
            self.confirm_pending = True
            self._show_message("Haetaan paikkakuntia...")
            self._request()
            return "break"
        else:
            place = None
        self._submit_choice(query, place)
        return "break"

    def _submit_choice(self, query: str, place: dict | None) -> None:
        if place is not None:
            query = place["name"]
            self.set_text(query, place)
        else:
            self.dismiss()
            self.editing = False
        self.submit(query, place)

    def _finish_editing(self) -> None:
        self.entry.selection_clear()
        if self.focus_get() in (self.entry, self.listbox, self.search_button):
            self.master.focus_set()

    def _show_message(self, text: str) -> None:
        self.listbox.pack_forget()
        self.message.configure(text=text)
        self.message.pack(fill="x")
        self.reposition()

    @staticmethod
    def _labels(places: list[dict]) -> tuple[str, ...]:
        parts = [
            list(dict.fromkeys(place[key] for key in ("name", "admin1", "country") if place.get(key)))
            for place in places
        ]
        # Add local context immediately after the name, ahead of the shared
        # region and country that may be ellipsized in the dropdown.
        for field in ("admin3", "admin2", "coordinates"):
            keys = [", ".join(row).casefold() for row in parts]
            counts = Counter(keys)
            if len(counts) == len(keys):
                break
            for place, row, key in zip(places, parts, keys):
                if counts[key] > 1:
                    detail = (
                        f"{place['latitude']}°, {place['longitude']}°"
                        if field == "coordinates" else place.get(field)
                    )
                    if detail and detail not in row:
                        row.insert(1, detail)
        return tuple(", ".join(row) for row in parts)

    def reposition(self) -> None:
        if self.closed or not (self.rows or self.message.winfo_manager()):
            return
        parent = self.master
        px = self._px
        width = max(1, min(px(380), parent.winfo_width() - px(20)))
        right = self.entry.winfo_rootx() - parent.winfo_rootx() + self.entry.winfo_width() + px(5)
        x = max(px(10), min(right - width, parent.winfo_width() - width - px(10)))
        y = self.entry.winfo_rooty() - parent.winfo_rooty() + self.entry.winfo_height() + px(3)
        self.place(x=x, y=y, width=width)
        self.lift()
        full_labels = self._labels(self.rows)
        label_key = (width, full_labels, self.row_font.actual(), self.tk.call("tk", "scaling"))
        if label_key != self._fitted_labels_key:
            self._fitted_labels = tuple(
                fit_text(label, width - px(18), self.row_font.measure) for label in full_labels
            )
            self._fitted_labels_key = label_key
        labels = self._fitted_labels
        if labels == self.listbox.get(0, "end"):
            return
        selection = self.listbox.curselection()
        self.listbox.delete(0, "end")
        if labels:
            self.listbox.insert("end", *labels)
        if self.rows:
            self._select(min(selection[0] if selection else 0, len(self.rows) - 1))

    def _select(self, index: int) -> None:
        self.listbox.selection_clear(0, "end")
        self.listbox.selection_set(index)
        self.listbox.activate(index)
        self.listbox.see(index)

    def _move(self, direction: int) -> str:
        if self.rows:
            selection = self.listbox.curselection()
            index = selection[0] if selection else 0
            self._select(max(0, min(len(self.rows) - 1, index + direction)))
        elif not self.ready and self.debounce_job is None:
            self._open_suggestions()
        return "break"

    def _hover(self, event) -> None:
        if self.rows:
            index = self.listbox.nearest(event.y)
            if self.listbox.curselection() != (index,):
                self._select(index)

    def _click(self, event) -> str:
        if self.rows:
            self._hover(event)
            self.confirm()
        return "break"

    def handle_escape(self, _event=None):
        if self.winfo_manager() or self.confirm_pending:
            self.dismiss()
            return "break"
        return None

    def _outside_click(self, event) -> None:
        if event.widget not in (self.entry, self.listbox, self.search_button):
            self.hide()

    def _focus_out(self, _event=None) -> None:
        if self.focus_job is None and not self.closed:
            self.focus_job = self.after_idle(self._check_focus)

    def _check_focus(self) -> None:
        self.focus_job = None
        focused = self.focus_get()
        # A confirmed search survives switching windows or hiding the card.
        if self.confirm_pending and focused == self.master:
            return
        if focused not in (self.entry, self.listbox, self.search_button):
            self.hide()

    def destroy(self) -> None:
        self.closed = True
        self.dismiss()
        if self.focus_job is not None:
            self.after_cancel(self.focus_job)
        self.variable.trace_remove("write", self.trace_id)
        self.popup.unbind("<Button-1>", self.click_binding)
        self.popup.unbind("<FocusOut>", self.focus_binding)
        super().destroy()
