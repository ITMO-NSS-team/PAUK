"""Read submitted fields from the same HTML the browser receives."""

from html.parser import HTMLParser


def form_data(form, **changes):
    """Keep hidden and readonly values, but allow edits only through available controls."""
    for name, value in changes.items():
        if name in form["editable"]:
            continue
        if not any(option["value"] == value for option in form["selects"].get(name, ())):
            raise AssertionError(f"{name!r} is not editable or the requested option is unavailable")
    return {**form["fields"], **changes}


class RenderedForms(HTMLParser):
    def __init__(self, body):
        super().__init__()
        self.forms = []
        self.current = None
        self.button = None
        self.select = None
        self.option = None
        self.optgroup_disabled = False
        self.fieldsets = []
        self.inputs = []
        self.feed(body)
        # Review radio buttons precede the form they reference.
        owners = {form["id"]: form for form in self.forms if form["id"]}
        for parent, attrs in self.inputs:
            form = owners.get(attrs["form"]) if "form" in attrs else parent
            if form is not None:
                self._input(form, attrs)

    @staticmethod
    def _input(form, attrs):
        kind = attrs.get("type", "text").lower()
        name = attrs["name"]
        if kind in ("radio", "checkbox"):
            value = attrs.get("value", "on")
            form["selects"].setdefault(name, []).append({"value": value})
            if "checked" in attrs:
                form["fields"][name] = value
        elif kind not in ("submit", "reset", "button", "image"):
            form["fields"][name] = attrs.get("value", "")
            if kind != "hidden" and "readonly" not in attrs:
                form["editable"].add(name)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        disabled = "disabled" in attrs or any(self.fieldsets)
        if tag == "fieldset":
            self.fieldsets.append(disabled)
        elif tag == "form":
            self.current = {"id": attrs.get("id"), "action": attrs.get("action"),
                            "method": attrs.get("method", "get").lower(), "editable": set(),
                            "fields": {}, "buttons": [], "selects": {}}
            self.forms.append(self.current)
        elif tag == "input" and not disabled and attrs.get("name"):
            self.inputs.append((self.current, attrs))
        elif tag == "button" and self.current is not None and not disabled:
            if attrs.get("type", "submit").lower() == "submit":
                self.button = {"name": attrs.get("name"), "value": attrs.get("value", ""), "text": ""}
                self.current["buttons"].append(self.button)
        elif tag == "select" and self.current is not None and not disabled:
            self.select = attrs.get("name")
            self.selected = False
            if self.select:
                self.current["selects"][self.select] = []
        elif tag == "optgroup":
            self.optgroup_disabled = disabled
        elif tag == "option" and self.select:
            self.option = None
            fields = self.current["fields"]
            if disabled or self.optgroup_disabled:
                if "selected" in attrs:
                    fields.pop(self.select, None)
                    self.selected = True
                return
            self.option = {"value": attrs.get("value", ""), "text": ""}
            options = self.current["selects"][self.select]
            options.append(self.option)
            if "selected" in attrs or (len(options) == 1 and not self.selected):
                fields[self.select] = self.option["value"]

    def handle_data(self, data):
        if self.button is not None:
            self.button["text"] += data
        if self.option is not None:
            self.option["text"] += data

    def handle_endtag(self, tag):
        if tag == "form":
            self.current = None
        elif tag == "button":
            self.button = None
        elif tag == "fieldset":
            self.fieldsets.pop()
        elif tag == "select":
            self.select = self.option = None
            self.optgroup_disabled = False
        elif tag == "optgroup":
            self.optgroup_disabled = False
        elif tag == "option":
            self.option = None

    def with_button(self, caption, **fields):
        """Return the fields submitted by an enabled POST button."""
        for form in self.forms:
            if form["method"] != "post":
                continue
            if any(form["fields"].get(name) != value for name, value in fields.items()):
                continue
            for button in form["buttons"]:
                if caption in button["text"]:
                    fields = dict(form["fields"])
                    if button["name"]:
                        fields[button["name"]] = button["value"]
                    return {**form, "fields": fields}
        raise AssertionError(f"no POST form with submit button {caption!r}")
