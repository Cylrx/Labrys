"""Labrys-style inline interactive forms with history ghost suggestions and Tab completion."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.auto_suggest import AutoSuggest, Suggestion
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.history import DummyHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Dimension, HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.processors import AfterInput, ConditionalProcessor
from prompt_toolkit.filters import Condition
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import TextArea

from lab_tensorboard import store
from lab_tensorboard.errors import LabTensorBoardError


@dataclass
class FieldSpec:
    """Definition of one inline form field matching Labrys's Field UX."""

    name: str
    label: str
    candidates: list[str] = field(default_factory=list)
    placeholder: str = ""
    optional: bool = False


class Candidates(AutoSuggest):
    """Ghost suggestion provider backed by previously entered field values."""

    def __init__(self, values: Sequence[str]) -> None:
        self.values = list(dict.fromkeys(v for v in values if v))
        self.index = -1

    def get_suggestion(self, buffer, document):
        if not self.values:
            return None
        text = document.text
        if not text:
            return Suggestion(self.values[max(0, self.index)])
        for candidate in self.values:
            if candidate.startswith(text) and candidate != text:
                return Suggestion(candidate[len(text) :])
        return None

    def top_candidate(self) -> str | None:
        return self.values[max(0, self.index)] if self.values else None

    def cycle(self, direction: int) -> str | None:
        if not self.values:
            return None
        self.index = 0 if self.index < 0 else (self.index + direction) % len(self.values)
        return self.values[self.index]


class _FieldRow:
    def __init__(
        self,
        spec: FieldSpec,
        *,
        label_width: int,
        on_advance: Callable[[], None],
        on_prev: Callable[[], None],
        on_submit: Callable[[], None],
        is_last: bool,
    ) -> None:
        self.spec = spec
        self.candidates = Candidates(spec.candidates)
        self.area = TextArea(
            text="",
            multiline=False,
            height=1,
            wrap_lines=False,
            history=DummyHistory(),
            width=Dimension(preferred=48, max=64),
            auto_suggest=self.candidates,
            input_processors=[
                ConditionalProcessor(
                    AfterInput([("class:muted", spec.placeholder)]),
                    Condition(
                        lambda: (
                            bool(spec.placeholder)
                            and not self.area.text
                            and not self.area.buffer.suggestion
                        )
                    ),
                )
            ],
        )

        def refresh_suggestion(_buffer) -> None:
            self.area.buffer.suggestion = self.candidates.get_suggestion(
                self.area.buffer, self.area.buffer.document
            )

        self.area.buffer.on_text_changed += refresh_suggestion
        refresh_suggestion(self.area.buffer)

        keys = KeyBindings()

        @keys.add("tab")
        def accept_or_next(event) -> None:
            suggestion = self.candidates.get_suggestion(self.area.buffer, self.area.buffer.document)
            if suggestion is not None:
                self.area.text = self.area.text + suggestion.text
                self.area.buffer.cursor_position = len(self.area.text)
            else:
                on_advance()

        @keys.add("s-tab")
        def prev_field(event) -> None:
            on_prev()

        @keys.add("up")
        def history_prev(event) -> None:
            value = self.candidates.cycle(1)
            if value is not None:
                self.area.text = value
                self.area.buffer.cursor_position = len(value)
            else:
                on_prev()

        @keys.add("down")
        def history_next(event) -> None:
            value = self.candidates.cycle(-1)
            if value is not None:
                self.area.text = value
                self.area.buffer.cursor_position = len(value)
            else:
                on_advance()

        @keys.add("enter")
        def handle_enter(event) -> None:
            if not self.area.text:
                top = self.candidates.top_candidate()
                if top is not None and not spec.optional:
                    self.area.text = top
                    self.area.buffer.cursor_position = len(top)
            if is_last:
                on_submit()
            else:
                on_advance()

        self.area.control.key_bindings = keys

        def label_tokens() -> StyleAndTextTuples:
            focused = get_app().layout.has_focus(self.area)
            style = "class:accent" if focused else ""
            prefix = "› " if focused else "  "
            return [(style, prefix + spec.label)]

        self.container = VSplit(
            [
                Window(FormattedTextControl(label_tokens), width=label_width, height=1),
                Window(width=2),
                self.area,
            ]
        )

    @property
    def value(self) -> str:
        return self.area.text.strip()


def run_form(
    title: str,
    description: str,
    fields: Sequence[FieldSpec],
    validate: Callable[[dict[str, str]], None],
) -> dict[str, str]:
    """Run a Labrys-styled inline terminal form and return validated field values."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise LabTensorBoardError("Interactive input requires a terminal. Pass CLI flags instead.", 2)

    error_message = [""]
    rows: list[_FieldRow] = []
    app_ref: list[Application[dict[str, str] | None]] = []

    def focus_index(idx: int) -> None:
        if app_ref and rows:
            app_ref[0].layout.focus(rows[idx % len(rows)].area)

    def submit() -> None:
        values = {row.spec.name: row.value for row in rows}
        try:
            validate(values)
        except LabTensorBoardError as exc:
            error_message[0] = str(exc)
            if app_ref:
                app_ref[0].invalidate()
            return
        if app_ref:
            app_ref[0].exit(result=values)

    label_width = max(len(spec.label) for spec in fields) + 2
    for idx, spec in enumerate(fields):
        rows.append(
            _FieldRow(
                spec,
                label_width=label_width,
                on_advance=lambda i=idx: focus_index(i + 1),
                on_prev=lambda i=idx: focus_index(i - 1),
                on_submit=submit,
                is_last=(idx == len(fields) - 1),
            )
        )

    keys = KeyBindings()

    @keys.add("escape")
    @keys.add("c-c")
    def cancel(event) -> None:
        event.app.exit(result=None)

    def header_tokens() -> StyleAndTextTuples:
        return [("class:accent", "◆ lab"), ("class:muted", "  /  "), ("class:heading", title)]

    def error_tokens() -> StyleAndTextTuples:
        if not error_message[0]:
            return []
        return [("class:bad", "✕ "), ("", error_message[0])]

    no_color = "NO_COLOR" in os.environ
    style = Style.from_dict(
        {
            "accent": "bold" if no_color else "ansicyan bold",
            "heading": "bold",
            "muted": "" if no_color else "dim",
            "bad": "bold" if no_color else "ansired",
            "auto-suggestion": "" if no_color else "dim",
        }
    )

    body_widgets = [
        Window(height=1),
        Window(FormattedTextControl(header_tokens), height=1),
        Window(FormattedTextControl([("class:muted", f"  {description}")]), height=1),
        Window(height=1),
        *[row.container for row in rows],
        Window(height=1),
        Window(FormattedTextControl(error_tokens), height=1),
        Window(
            FormattedTextControl(
                [("class:muted", "  Tab accept/next · ↑↓ history · Enter confirm · Esc cancel")]
            ),
            height=1,
        ),
    ]

    app: Application[dict[str, str] | None] = Application(
        layout=Layout(HSplit(body_widgets), focused_element=rows[0].area),
        key_bindings=keys,
        full_screen=False,
        erase_when_done=True,
        style=style,
    )
    app_ref.append(app)
    result = app.run()
    if result is None:
        raise LabTensorBoardError("Cancelled.", 130)
    return result


def prompt_cluster_config(
    state: store.State, *, initial_cluster: str | None = None
) -> tuple[str, store.ClusterTarget]:
    """Prompt for one cluster's TensorBoard source using remembered field history."""
    existing = state.clusters.get(initial_cluster) if initial_cluster else None
    if existing is None and len(state.clusters) == 1 and initial_cluster is None:
        only_cid, existing = next(iter(state.clusters.items()))
        initial_cluster = only_cid

    fields = [
        FieldSpec(
            "cluster",
            "Cluster",
            candidates=state.candidates("cluster", prefer=initial_cluster),
            placeholder="registered lab cluster id",
        ),
        FieldSpec(
            "namespace",
            "Namespace",
            candidates=state.candidates(
                "namespace", prefer=existing.namespace if existing else None
            ),
            placeholder="kubernetes namespace",
        ),
        FieldSpec(
            "pod",
            "Pod",
            candidates=state.candidates("pod", prefer=existing.pod if existing else None),
            placeholder="pod name (Kubeflow notebooks end in -0)",
        ),
        FieldSpec(
            "remote_dir",
            "Remote directory",
            candidates=state.candidates(
                "remote_dir", prefer=existing.remote_dir if existing else None
            ),
            placeholder="/path/to/tensorboard/root",
        ),
    ]

    validated: dict[str, object] = {}

    def validate(values: dict[str, str]) -> None:
        cid = store.validate_cluster_id(values["cluster"])
        saved_target = state.clusters.get(cid)
        target = store.ClusterTarget(
            namespace=store.validate_namespace(values["namespace"]),
            pod=store.validate_pod(values["pod"]),
            remote_dir=store.validate_remote_dir(values["remote_dir"]),
            container=saved_target.container if saved_target is not None else None,
        )
        validated["cluster"] = cid
        validated["target"] = target

    run_form(
        "TensorBoard config",
        "Encrypted local history · Tab completes previous entries",
        fields,
        validate,
    )
    return str(validated["cluster"]), validated["target"]  # type: ignore[return-value]


def prompt_duration(state: store.State) -> str:
    """Prompt for watch-mode Labrys session duration with remembered history."""
    candidates = state.candidates("duration")
    if not candidates:
        candidates = ["24h", "72h", "6h"]

    fields = [
        FieldSpec(
            "duration",
            "Session duration",
            candidates=candidates,
            placeholder="e.g. 6h, 24h, 3d",
        )
    ]

    def validate(values: dict[str, str]) -> None:
        store.validate_duration(values["duration"])

    values = run_form(
        "TensorBoard",
        "How long should Labrys keep this cluster session open?",
        fields,
        validate,
    )
    return store.validate_duration(values["duration"])
