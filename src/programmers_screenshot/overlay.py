"""The full-screen overlay: a frozen screenshot you mark up and then capture.

The screen is captured before this window appears and painted back as the
background, so menus and animations hold still while you work. Nothing is
captured until the Capture button (or Enter) says so; until then the tools
just build up a scene.
"""

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")

from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from . import capture, painting, preferences, theme, toolbar as toolbar_module
from .geometry import Rect, circle_touches, union
from .actions import SetRegion
from .render import Renderer
from .settings import SettingValues

HINT = "Drag to mark a region  ·  Enter or Capture takes it  ·  Esc to cancel"
RECORD_HINT = (
    "Drag to mark a region  ·  Enter or Capture starts recording  ·  Esc to cancel"
)

GRAB_RETRY_MS = 50
GRAB_ATTEMPTS = 20
DAMAGE_MARGIN = 8  # px of slack round a partial redraw


def _erased(item, circles):
    """The mark as the sweep in progress would leave it."""
    box = item.bounds()
    if box is None:
        return item
    touching = [c for c in circles if circle_touches(box, c)]
    return item.with_erasure(touching) if touching else item


def _shift_held(event):
    """Whether Shift was down for a pointer event, which constrains a drag."""
    return bool(event.state & Gdk.ModifierType.SHIFT_MASK)


class _Shifted:
    """A pointer event moved from one window's coordinates into the overlay's."""

    def __init__(self, event, dx, dy):
        self._event = event
        self.x = event.x + dx
        self.y = event.y + dy

    def __getattr__(self, name):
        return getattr(self._event, name)


class _Windows:
    """The overlay's windows, each with the overlay area it shows, as one.

    Redraws are asked for in overlay coordinates and passed to every window
    shifted into its own; cairo drops whatever falls outside it.
    """

    def __init__(self, windows):
        self.windows = windows

    def get_display(self):
        return self.windows[0][0].get_display()

    def queue_draw(self):
        for window, _area in self.windows:
            window.queue_draw()

    def queue_draw_area(self, x, y, width, height):
        for window, area in self.windows:
            window.queue_draw_area(int(x - area.x), int(y - area.y), width, height)

    def show_all(self):
        for window, _area in self.windows:
            window.show_all()

    def show(self):
        for window, _area in self.windows:
            window.show()

    def hide(self):
        for window, _area in self.windows:
            window.hide()

    def destroy(self):
        for window, _area in self.windows:
            window.destroy()


class Overlay:
    """Runs a modal session and returns the captured pixbuf, or None.

    With `region_only`, what comes back is the region itself rather than a
    picture of it: a recording wants the rectangle to point ffmpeg at, and
    nothing that gets drawn on a screenshot can be baked into a video.
    """

    def __init__(self, pixbuf, bounds, tools, region_only=False, record=False):
        # Everything about turning marks into a picture lives in the renderer;
        # this class is the window, the pointer and the toolbars around it.
        self.renderer = Renderer(pixbuf, bounds)
        self.pixbuf = pixbuf
        self.bounds = bounds
        self.scale = self.renderer.scale
        self.scene = self.renderer.scene

        self.tools = tools
        self.active_tool = tools[0]
        self.region_only = region_only
        self.hint = RECORD_HINT if region_only else HINT
        #: Whether a Record button is offered at all: whoever built this
        #: overlay has already worked out whether this machine can record.
        self.record = record
        #: Set when the result is an area to record rather than a picture.
        self.recording = False
        self.values = SettingValues()

        self.result = None
        self.pointer = None
        self._dragging = False
        self._pressed_button = None
        self._last_damage = None
        self._grab_attempts = 0

        self.window = self._build_window()
        self._connect()
        # A bar on every monitor, so the controls are wherever you are looking.
        # The one the pointer started on comes first and counts as primary.
        self.monitors = self._overlay_monitors()
        self.monitor = self.monitors[0]
        stored = preferences.load()
        origin = stored.get("palette")
        self.toolbars = toolbar_module.Toolbars(
            tools, self.monitors, self.values,
            stored.get("toolbar", preferences.BAR),
            tuple(origin) if origin else None,
            record=record,
        )
        self._moving_palette = None   # pointer offset while dragging it

    # -- setup -------------------------------------------------------------

    def _build_window(self):
        """The overlay's windows, behind one object that stands for them all.

        X11 gets one override-redirect window placed over the whole virtual
        screen. Wayland lets a client neither place a window nor span monitors,
        and a plain fullscreen() lands on just one of them, so there it is one
        fullscreen window per monitor, each showing its own slice.
        """
        display = Gdk.Display.get_default()
        if capture.is_x11(display):
            window = self._new_window(Gtk.WindowType.POPUP)
            window.move(int(self.bounds.x), int(self.bounds.y))
            window.resize(int(self.bounds.width), int(self.bounds.height))
            return _Windows([(window, Rect(0, 0, self.bounds.width, self.bounds.height))])
        screen = Gdk.Screen.get_default()
        windows = []
        for index, monitor in enumerate(capture.monitor_rects(display)):
            window = self._new_window(Gtk.WindowType.TOPLEVEL)
            window.fullscreen_on_monitor(screen, index)
            windows.append((window, monitor.translated(-self.bounds.x, -self.bounds.y)))
        return _Windows(windows)

    def _new_window(self, kind):
        window = Gtk.Window(type=kind)
        window.set_app_paintable(True)
        window.set_decorated(False)
        window.set_keep_above(True)
        window.set_skip_taskbar_hint(True)
        window.set_skip_pager_hint(True)
        window.set_default_size(int(self.bounds.width), int(self.bounds.height))
        window.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.KEY_PRESS_MASK
        )
        return window

    def _connect(self):
        """Wire every window up, in overlay coordinates.

        Each window sees its own corner as (0, 0), so the draw is shifted by
        its monitor's offset and so is every pointer event. A drag carried
        from one monitor onto another keeps reporting to the window it started
        in, past its edge, which comes out right once shifted the same way.
        """
        for window, area in self.window.windows:
            offset = (area.x, area.y)
            window.connect("realize", self._on_realize)
            window.connect("map-event", self._on_map)
            window.connect("draw", self._draw_shifted, offset)
            for signal, handler in (
                ("button-press-event", self._on_press),
                ("button-release-event", self._on_release),
                ("motion-notify-event", self._on_motion),
            ):
                window.connect(signal, lambda w, e, o, h=handler: h(w, _Shifted(e, *o)), offset)
            window.connect("key-press-event", self._on_key)
            window.connect("destroy", lambda *_: Gtk.main_level() and Gtk.main_quit())

    def _draw_shifted(self, widget, cr, offset):
        cr.translate(-offset[0], -offset[1])
        return self._on_draw(widget, cr)

    def _overlay_monitors(self):
        """Every monitor in overlay coordinates, the pointer's one first."""
        display = Gdk.Display.get_default()
        x, y = capture.pointer_position(display)
        offset = (-self.bounds.x, -self.bounds.y)
        active = capture.monitor_at(display, x, y).translated(*offset)
        monitors = [rect.translated(*offset) for rect in capture.monitor_rects(display)]
        if not monitors:
            return [active]
        monitors.sort(key=lambda rect: rect != active)  # stable: active first
        return monitors

    def run(self):
        self.window.show_all()
        Gtk.main()
        return self.result

    # -- window plumbing ---------------------------------------------------

    @property
    def surface(self):
        """The frozen screen as a cairo surface."""
        return self.renderer.surface

    def _on_realize(self, widget):
        # Remake it against the window, which lets X keep it server-side.
        self.renderer.surface = Gdk.cairo_surface_create_from_pixbuf(
            self.pixbuf, 1, widget.get_window()
        )
        self._set_cursor("crosshair")

    def _on_map(self, widget, event):
        # Only a single window can hold the grab. On Wayland, GTK fakes one by
        # sending every pointer event to the grabbing window, which would
        # leave the other monitors' windows deaf.
        if len(self.window.windows) == 1:
            self._grab_attempts = 0
            GLib.idle_add(self._take_grab)
        return False

    def _take_grab(self):
        """Own the pointer and keyboard. The hotkey that launched us may still
        hold a grab, so retry briefly before giving up and running without."""
        seat = self.window.get_display().get_default_seat()
        status = seat.grab(
            self.window.windows[0][0].get_window(),
            Gdk.SeatCapabilities.ALL,
            True,
            self._cursor("crosshair"),
            None,
            None,
            None,
        )
        if status == Gdk.GrabStatus.SUCCESS:
            return False
        self._grab_attempts += 1
        if self._grab_attempts < GRAB_ATTEMPTS:
            GLib.timeout_add(GRAB_RETRY_MS, self._take_grab)
        return False

    def _cursor(self, name):
        return Gdk.Cursor.new_from_name(self.window.get_display(), name)

    def _set_cursor(self, name):
        cursor = self._cursor(name)
        for window, _area in self.window.windows:
            if window.get_window() is not None:
                window.get_window().set_cursor(cursor)

    def _finish(self, result):
        self.result = result
        self.window.get_display().get_default_seat().ungrab()
        self.window.destroy()

    def canvas(self):
        return self.renderer.canvas()

    # -- intent ------------------------------------------------------------

    def capture_region(self):
        """What Capture would take: the region, or everything."""
        return self.renderer.capture_region()

    def _capture_now(self):
        # Anything half-finished has to join the scene first: render() draws
        # the scene and nothing else, so uncommitted work would be missing
        # from the image.
        self.scene.do(self.active_tool.commit())
        if self.region_only:
            # The whole session was started to record something, so Capture
            # is the button that starts it.
            self._record_now()
            return
        self._finish(self.render())

    def _record_now(self):
        """Finish with the area to record rather than a picture of it.

        Whatever has been drawn stays behind. A recording is of the live
        screen, and the marks were made on a frozen frame of it -- they would
        be a still picture pasted over moving video, describing a moment that
        has already gone.
        """
        self.scene.do(self.active_tool.commit())
        self.recording = True
        self._finish(self.capture_region())

    def render(self):
        """Bake the frozen screen plus every annotation into a pixbuf."""
        return self.renderer.render()

    def _opens_flyout(self, button, x, y):
        """True if the click landed on the corner marker rather than the tool."""
        if x is None or not toolbar_module.Toolbar.has_flyout(button):
            return False
        if not toolbar_module.Toolbar.flyout_marker(button).contains(x, y):
            return False
        for bar in self.toolbars.bars:
            if button in bar.buttons:
                bar.open_flyout(button)
        self.window.queue_draw()
        return True

    def _choose_tool(self, tool):
        if tool is self.active_tool:
            return
        self.scene.do(self.active_tool.commit())
        self.active_tool.cancel()
        self.active_tool = tool
        self.toolbars.show_settings_for(tool)
        self.window.queue_draw()

    def _activate(self, button, x=None, y=None):
        if button.kind == toolbar_module.TOOL:
            if self._opens_flyout(button, x, y):
                return
            self._choose_tool(self.toolbars.shown(button))
        elif button.kind == toolbar_module.CAPTURE:
            self._capture_now()
        elif button.kind == toolbar_module.RECORD:
            self._record_now()
        elif button.kind == toolbar_module.CANCEL:
            self._finish(None)
        elif button.kind == toolbar_module.SETTINGS:
            self._edit_preferences()
        elif button.kind == toolbar_module.VARIANT:
            if button.setting is None:
                # A member of a group. Remembered, so the group button keeps
                # showing it and one click picks it next time.
                self.toolbars.choose_member(button)
            else:
                # A variant of one tool: you chose "arrow", not "arrow, and
                # separately please switch to the line tool".
                self.values.set(button.setting, button.value)
            self.toolbars.close_flyouts()
            self._choose_tool(button.tool)
            self.window.queue_draw()
        elif button.kind == toolbar_module.SETTING:
            self.values.set(button.setting, button.value)
            self.active_tool.settings_changed(
                self.values.snapshot(self.active_tool.settings)
            )
            self.window.queue_draw()

    def _edit_preferences(self):
        """Open the settings window, getting out of its way first.

        Two things stop a dialog working over this overlay. It holds a grab on
        the pointer and the keyboard, so a window opened underneath it gets no
        events. And on X11 the overlay is override-redirect: it bypasses the
        window manager and sits above everything, so a dialog opened over it
        maps for a frame and is then buried, leaving the program apparently
        frozen in the dialog's own event loop with no reachable way out.

        Neither is worth fighting. Drop the grab, hide the overlay for as long
        as the window is up, and put it back afterwards. The screen underneath
        is a still image either way, so there is nothing to see meanwhile.
        Showing the window again re-runs map-event, which retakes the grab.
        """
        self.window.get_display().get_default_seat().ungrab()
        self.window.hide()
        try:
            chosen = preferences.edit()
        finally:
            self.window.show()
        self._apply_toolbar_mode(chosen)
        # The pointer was elsewhere the whole time, so any hover is stale.
        self.toolbars.set_hover(-1, -1)
        self.window.queue_draw()

    def _apply_toolbar_mode(self, chosen):
        """Swap bar for palette, or back, without waiting for a restart.

        The settings window is opened from the toolbar, so leaving this until
        next launch would mean toggling it and seeing nothing happen.
        """
        wanted = (chosen or {}).get("toolbar", preferences.BAR)
        if wanted == self.toolbars.mode:
            return
        origin = (chosen or {}).get("palette")
        self.toolbars = toolbar_module.Toolbars(
            self.tools, self.monitors, self.values, wanted,
            tuple(origin) if origin else None, self.toolbars.chosen,
            record=self.record,
        )
        self.toolbars.show_settings_for(self.active_tool)

    # -- input -------------------------------------------------------------

    def _on_press(self, widget, event):
        if event.button != 1:
            self._finish(None)
            return True

        if self.toolbars.grab_at(event.x, event.y):
            # Neither a button nor a canvas gesture: the palette is being
            # picked up. The offset keeps it from jumping under the pointer.
            palette = self.toolbars.palette
            self._moving_palette = (event.x - palette.rect.x,
                                    event.y - palette.rect.y)
            return True

        if self.toolbars.covers(event.x, event.y):
            # Remember which button went down so a press-then-drag-away does
            # not fire it; the release decides.
            self._pressed_button = self.toolbars.button_at(event.x, event.y)
            return True

        if self.toolbars.close_flyouts():
            self.window.queue_draw()

        self._pressed_button = None
        # Clicking away is how a tool with lingering state is told it is done.
        self.scene.do(self.active_tool.commit())

        # Starting a new region drops the old one there and then. Leaving it
        # on the scene meant it stayed drawn nowhere near the new gesture, and
        # the new drag appeared to rub it out as it swept across.
        dropped = self.active_tool.sets_region and self.scene.region is not None
        if dropped:
            self.scene.do(SetRegion(None))

        was_idle = self._idle()
        self._dragging = True
        self._last_damage = None
        # Some tools need to read the frozen screen when the gesture ends, and
        # only drawing is handed a canvas. Give them one for the whole gesture.
        self.active_tool.canvas = self.canvas()
        self.active_tool.begin(
            (event.x, event.y), self.values.snapshot(self.active_tool.settings)
        )
        if was_idle or dropped:
            # The hint, the guides and the old region all sit outside any
            # damage the gesture will report, so repaint the lot once.
            self.window.queue_draw()
        else:
            self._redraw_gesture()
        return True

    def _on_motion(self, widget, event):
        previous = self.pointer
        self.pointer = (event.x, event.y)

        if self._moving_palette is not None:
            self._drag_palette(event)
            return True

        if self._dragging:
            self.active_tool.extend((event.x, event.y), _shift_held(event))
            self._redraw_gesture()
            return True

        over_bar = self.toolbars.covers(event.x, event.y)
        self._set_cursor("default" if over_bar else "crosshair")
        if self.toolbars.set_hover(event.x, event.y):
            self.window.queue_draw()
        else:
            self._redraw_guides(previous)
        return True

    def _drag_palette(self, event):
        """Move the palette, repainting only what it left and where it landed."""
        palette = self.toolbars.palette
        vacated = palette.whole()
        offset_x, offset_y = self._moving_palette
        palette.move_to(event.x - offset_x, event.y - offset_y)
        for area in (vacated, palette.whole()):
            grown = area.grown(2)
            self.window.queue_draw_area(
                int(grown.x), int(grown.y), int(grown.width), int(grown.height)
            )

    def _remember_palette(self):
        rect = self.toolbars.palette.rect
        stored = preferences.load()
        stored["palette"] = [rect.x, rect.y]
        preferences.save(stored)

    def _redraw_guides(self, previous):
        """Move the crosshair without repainting the whole screen.

        Two thin strips per position: the lines are long but only a few pixels
        thick, so this stays cheap even across a 5360px screen.
        """
        if not self._idle():
            return
        width, height = int(self.bounds.width), int(self.bounds.height)
        for point in (previous, self.pointer):
            if point is None:
                continue
            x, y = int(point[0]), int(point[1])
            self.window.queue_draw_area(0, y - 2, width, 5)
            self.window.queue_draw_area(x - 2, 0, 5, height)

    def _on_release(self, widget, event):
        if event.button != 1:
            return True

        if self._moving_palette is not None:
            self._moving_palette = None
            self._remember_palette()
            return True

        if self._pressed_button is not None:
            button = self._pressed_button
            self._pressed_button = None
            if button.rect.contains(event.x, event.y):
                self._activate(button, event.x, event.y)
            return True

        if self._dragging:
            self._dragging = False
            self.scene.do(
                self.active_tool.finish((event.x, event.y), _shift_held(event))
            )
            self._last_damage = None
            self.window.queue_draw()
        return True

    def _on_key(self, widget, event):
        key = Gdk.keyval_name(event.keyval)
        control = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(event.state & Gdk.ModifierType.SHIFT_MASK)

        # The active tool gets first refusal. Typing needs Enter and Escape,
        # which would otherwise capture and close.
        if self.active_tool.key_press(key, event.string, control, shift):
            self._redraw_gesture()
            return True

        if control and key in ("z", "Z"):
            changed = self.scene.redo() if shift else self.scene.undo()
            if changed:
                self.window.queue_draw()
            return True
        if control and key in ("y", "Y"):
            if self.scene.redo():
                self.window.queue_draw()
            return True
        if key == "Escape":
            if self.toolbars.close_flyouts():
                self.window.queue_draw()
                return True
            if self._dragging:
                self._dragging = False
                self.active_tool.cancel()
                self.window.queue_draw()
            else:
                self._finish(None)
            return True
        if key in ("Return", "KP_Enter"):
            self._capture_now()
            return True
        return False

    # -- drawing -----------------------------------------------------------

    def _gesture_damage(self):
        """Everything the gesture in progress paints, chrome included."""
        areas = []
        bounds = self.active_tool.bounds()
        if bounds is not None:
            areas.append(bounds)
        pending = self.active_tool.pending_region()
        if pending is not None:
            areas.append(painting.region_damage(pending))
        return union(areas) if areas else None

    def _redraw_gesture(self):
        """Repaint only where the gesture is.

        A full repaint of the virtual screen per motion event is far too slow
        for freehand; the rectangle tool got away with it, the pen does not.
        The previous damage goes in too, so whatever the gesture has just moved
        off gets painted back.
        """
        damage = self._gesture_damage()
        if damage is None:
            self.window.queue_draw()
            return
        area = union([damage, self._last_damage] if self._last_damage else [damage])
        self._last_damage = damage
        grown = area.grown(DAMAGE_MARGIN)
        self.window.queue_draw_area(
            int(grown.x), int(grown.y), int(grown.width), int(grown.height)
        )

    def _on_draw(self, widget, cr):
        canvas = self.canvas()

        painting.draw_frozen_screen(cr, canvas)
        painting.use(cr, theme.SCREEN_DIM)
        cr.paint()

        # A region being dragged out stands in for the committed one, so that
        # only one area is ever undimmed and the annotations stay on top of it.
        region = self.active_tool.pending_region() or self.scene.region
        if region is not None:
            painting.draw_region(cr, canvas, region)

        # An eraser mid-sweep changes marks that are already down, so they are
        # drawn through what it has rubbed out so far rather than painted
        # whole and then covered up.
        erasing = self.active_tool.pending_erasure()
        for item in self.scene.items:
            if erasing:
                item = _erased(item, erasing)
            item.draw(cr)

        self.active_tool.preview(cr, canvas)

        if self._idle():
            self._draw_guides(cr)
            self._draw_hint(cr)

        self.toolbars.draw(cr, self.active_tool)
        self.toolbars.draw_flyouts(cr)
        if not self._dragging:
            # Hover is not tracked mid-gesture, so it would be stale.
            self.toolbars.draw_tooltip(cr)
        return True

    def _idle(self):
        """Nothing marked out and nothing in progress: show the guides."""
        return (
            not self._dragging
            and self.scene.region is None
            and not self.scene.items
            and self.active_tool.bounds() is None
        )

    def _draw_guides(self, cr):
        if self.pointer is None or self.toolbars.covers(*self.pointer):
            return
        x, y = self.pointer
        painting.use(cr, theme.GUIDE_LINE)
        cr.set_line_width(1.0)
        cr.move_to(0, y + 0.5)
        cr.line_to(self.bounds.width, y + 0.5)
        cr.move_to(x + 0.5, 0)
        cr.line_to(x + 0.5, self.bounds.height)
        cr.stroke()

    def _draw_hint(self, cr):
        """A one-line reminder, low and centred on every monitor.

        Repeated rather than left on one screen: with a toolbar everywhere,
        a screen with controls but no instructions reads as broken. It goes
        away as soon as anything is marked out.
        """
        painting.select_font(cr, theme.FONT_UI, theme.FONT_SIZE_HINT)
        width, height = painting.text_size(cr, self.hint)
        pad_x, pad_y = 14, 9
        for monitor in self.monitors:
            box = Rect(
                monitor.x + (monitor.width - width - pad_x * 2) / 2,
                monitor.y + monitor.height * 0.86,
                width + pad_x * 2,
                height + pad_y * 2,
            )
            painting.fill_rounded(cr, box, theme.HINT_BG)
            painting.draw_text(
                cr, self.hint, box.x + pad_x, box.y + pad_y, theme.HINT_TEXT
            )
