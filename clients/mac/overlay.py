"""
Voice-Type Overlay — плавающая пилюля с волной, как Flow Bar у Wispr Flow.

Всё AppKit живёт в главном потоке. Из других потоков дергать только
публичные функции внизу файла — они доставляют вызов через callAfter.
Формула волны и конфигурация панели — по образцу VoiceInk (open source).
"""

import math
import threading
import time

import objc
from AppKit import (
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSBackingStoreBuffered,
    NSBezierPath,
    NSButton,
    NSColor,
    NSFont,
    NSFontAttributeName,
    NSForegroundColorAttributeName,
    NSMakeRect,
    NSPanel,
    NSScreen,
    NSStatusWindowLevel,
    NSView,
    NSWorkspace,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorFullScreenAuxiliary,
    NSWindowStyleMaskBorderless,
    NSWindowStyleMaskNonactivatingPanel,
)
from Foundation import NSObject, NSTimer
from Foundation import NSAttributedString
from PyObjCTools import AppHelper

PILL_WIDTH, PILL_HEIGHT = 270, 44
CANCEL_WIDTH = 40
BOTTOM_MARGIN = 24

BAR_COUNT, BAR_WIDTH, BAR_GAP = 15, 3.0, 2.0
BAR_MIN, BAR_MAX = 4.0, 28.0

HIDDEN, RECORDING, PROCESSING, DONE, ERROR = range(5)
DONE_MESSAGE = "Готово, вставляй текст"


class WaveView(NSView):
    """Содержимое пилюли: фон + волна/текст в зависимости от состояния."""

    def initWithFrame_(self, frame):
        self = objc.super(WaveView, self).initWithFrame_(frame)
        if self is None:
            return None
        self.state = HIDDEN
        self.level = 0.0  # сглаженный уровень микрофона 0..1
        self.message = ""
        return self

    def drawRect_(self, rect):
        bounds = self.bounds()
        pill = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            bounds, bounds.size.height / 2, bounds.size.height / 2
        )
        NSColor.colorWithCalibratedWhite_alpha_(0.08, 0.88).set()
        pill.fill()

        if self.state in (RECORDING, PROCESSING):
            self._draw_bars(bounds)
        elif self.state in (DONE, ERROR):
            self._draw_message(bounds)

    def _draw_mic(self, bounds):
        x, y = 35, bounds.size.height / 2
        # A soft halo follows the voice. The glyph stays still for readability.
        radius = 15 + 4 * self.level
        NSColor.colorWithCalibratedRed_green_blue_alpha_(1, 0.30, 0.36, 0.24).set()
        NSBezierPath.bezierPathWithOvalInRect_(
            NSMakeRect(x - radius, y - radius, 2 * radius, 2 * radius)
        ).fill()
        NSColor.colorWithCalibratedRed_green_blue_alpha_(0.96, 0.23, 0.30, 1).set()
        NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(x - 15, y - 15, 30, 30)).fill()
        NSColor.whiteColor().set()
        NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            NSMakeRect(x - 3.25, y - 2, 6.5, 11), 3.25, 3.25
        ).fill()
        stand = NSBezierPath.bezierPath()
        stand.setLineWidth_(1.65)
        stand.setLineCapStyle_(1)  # round
        stand.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_(
            (x, y + 1), 6, 180, 360
        )
        stand.moveToPoint_((x, y - 5))
        stand.lineToPoint_((x, y - 8))
        stand.moveToPoint_((x - 3, y - 8))
        stand.lineToPoint_((x + 3, y - 8))
        stand.stroke()

    def _draw_bars(self, bounds):
        t = time.monotonic()
        recording = self.state == RECORDING
        count = 29 if recording else BAR_COUNT
        total = count * BAR_WIDTH + (count - 1) * BAR_GAP
        x = (bounds.size.width - CANCEL_WIDTH - total + (46 if recording else 0)) / 2
        mid_y = bounds.size.height / 2
        center = (count - 1) / 2

        if recording:
            self._draw_mic(bounds)
            NSColor.whiteColor().set()
        else:
            NSColor.colorWithCalibratedWhite_alpha_(0.65, 1.0).set()

        for i in range(count):
            # буст к центру: крайние столбики ниже, как у VoiceInk
            boost = 1.0 - 0.6 * (abs(i - center) / center)
            if self.state == RECORDING:
                amp = self.level * abs(math.sin(t * 8 + i * 0.5)) * boost
            else:
                # обработка: бегущая волна, микрофон уже не при чём
                amp = (0.5 + 0.5 * math.sin(t * 6 - i * 0.6)) * 0.5 * boost
            h = BAR_MIN + (BAR_MAX - BAR_MIN) * min(amp, 1.0)
            bar = NSMakeRect(x + i * (BAR_WIDTH + BAR_GAP), mid_y - h / 2, BAR_WIDTH, h)
            NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                bar, BAR_WIDTH / 2, BAR_WIDTH / 2
            ).fill()

    def _draw_message(self, bounds):
        color = (
            NSColor.colorWithCalibratedRed_green_blue_alpha_(0.42, 0.94, 0.88, 1)
            if self.state == DONE else NSColor.systemRedColor()
        )
        attrs = {
            NSFontAttributeName: (NSFont.systemFontOfSize_weight_(14, 0.23)
                                  if self.state == DONE else NSFont.systemFontOfSize_(13)),
            NSForegroundColorAttributeName: color,
        }
        text = objc.lookUpClass("NSString").stringWithString_(self.message)
        size = text.sizeWithAttributes_(attrs)
        text.drawAtPoint_withAttributes_(
            (
                (bounds.size.width - size.width) / 2,
                (bounds.size.height - size.height) / 2,
            ),
            attrs,
        )


class _Overlay(NSObject):
    """Владелец панели. Все методы вызывать только на главном потоке."""

    def init(self):
        self = objc.super(_Overlay, self).init()
        if self is None:
            return None

        rect = NSMakeRect(0, 0, PILL_WIDTH, PILL_HEIGHT)
        panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            rect,
            NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel,
            NSBackingStoreBuffered,
            False,
        )
        panel.setLevel_(NSStatusWindowLevel)
        panel.setBackgroundColor_(NSColor.clearColor())
        panel.setOpaque_(False)
        panel.setHasShadow_(True)
        panel.setIgnoresMouseEvents_(True)
        panel.setHidesOnDeactivate_(False)
        panel.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces
            | NSWindowCollectionBehaviorFullScreenAuxiliary
        )

        self.view = WaveView.alloc().initWithFrame_(rect)
        self.cancel_button = NSButton.alloc().initWithFrame_(
            NSMakeRect(PILL_WIDTH - CANCEL_WIDTH, 6, 32, 32)
        )
        self.cancel_button.setBordered_(False)
        self.cancel_button.setAttributedTitle_(NSAttributedString.alloc().initWithString_attributes_(
            "×", {NSFontAttributeName: NSFont.systemFontOfSize_(24),
                  NSForegroundColorAttributeName: NSColor.whiteColor()}
        ))
        self.cancel_button.setToolTip_("Отменить диктовку и перезапустить VoiceType")
        self.cancel_button.setAccessibilityLabel_("Отменить диктовку и перезапустить VoiceType")
        self.cancel_button.setTarget_(self)
        self.cancel_button.setAction_("cancelRecording:")
        self.cancel_button.setHidden_(True)
        self.view.addSubview_(self.cancel_button)
        panel.setContentView_(self.view)
        self.panel = panel
        self.timer = None
        self.hide_timer = None
        self.cancel_callback = None
        return self

    def cancelRecording_(self, _sender):
        if self.view.state in (RECORDING, PROCESSING) and self.cancel_callback:
            self.hidePanel_(None)
            self.cancel_callback()

    def _position(self):
        screen = NSScreen.mainScreen()
        if screen is None:
            return
        vf = screen.visibleFrame()
        x = vf.origin.x + (vf.size.width - PILL_WIDTH) / 2
        y = vf.origin.y + BOTTOM_MARGIN
        self.panel.setFrameOrigin_((x, y))

    def _show(self):
        self._position()
        self._cancel_hide()
        if self.timer is None:
            self.timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                1 / 30.0, self, "tick:", None, True
            )
        self.panel.orderFrontRegardless()

    def _cancel_hide(self):
        if self.hide_timer is not None:
            self.hide_timer.invalidate()
            self.hide_timer = None

    def tick_(self, _timer):
        self.view.setNeedsDisplay_(True)

    def setState_message_(self, state, message):
        self.view.state = state
        self.view.message = message
        can_cancel = state in (RECORDING, PROCESSING) and self.cancel_callback is not None
        self.cancel_button.setHidden_(not can_cancel)
        self.panel.setIgnoresMouseEvents_(not can_cancel)
        if state == HIDDEN:
            self.hidePanel_(None)
            return
        self._show()
        if state in (DONE, ERROR):
            self._cancel_hide()
            delay = 2.2 if state == DONE else 2.5
            self.hide_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                delay, self, "hidePanel:", None, False
            )

    def setLevel_(self, value):
        self.view.level = value

    def hidePanel_(self, _timer):
        self._cancel_hide()
        if self.timer is not None:
            self.timer.invalidate()
            self.timer = None
        self.view.state = HIDDEN
        self.cancel_button.setHidden_(True)
        self.panel.setIgnoresMouseEvents_(True)
        self.panel.orderOut_(None)


_overlay = None


def setup_app(cancel_callback=None):
    """Вызвать один раз из главного потока до run_forever()."""
    global _overlay
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    _overlay = _Overlay.alloc().init()
    _overlay.cancel_callback = cancel_callback


def run_forever():
    """Отдаёт главный поток событийному циклу AppKit. Не возвращается."""
    AppHelper.runEventLoop()


def front_application():
    """Return only the PID and bundle ID, accessing AppKit on its main thread."""
    ready = threading.Event()
    result = []

    def read():
        try:
            app = NSWorkspace.sharedWorkspace().frontmostApplication()
            if app is not None:
                result.append((app.processIdentifier(), app.bundleIdentifier()))
        finally:
            ready.set()

    if threading.current_thread() is threading.main_thread():
        read()
    else:
        AppHelper.callAfter(read)
    return result[0] if ready.wait(0.25) and result else None


# --- Потокобезопасный API для клавиатуры, записи и распознавания ---

def _set(state, message=""):
    AppHelper.callAfter(_overlay.setState_message_, state, message)


def show_recording():
    _set(RECORDING)


def set_level(value):
    AppHelper.callAfter(_overlay.setLevel_, max(0.0, min(1.0, value)))


def show_processing():
    _set(PROCESSING)


def show_done(text="✓  " + DONE_MESSAGE):
    _set(DONE, text)


def show_error(text="Ошибка"):
    _set(ERROR, text)


def hide():
    _set(HIDDEN)
