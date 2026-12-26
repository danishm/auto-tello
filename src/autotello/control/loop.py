"""The flight controller: one thread, 20 ticks a second, owns every movement."""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future

from ..drone.client import TelloClient
from ..events import EventLog
from ..perception.eyes import Eyes
from ..perception.guard import Guard
from .arbiter import HOVER, Arbiter, Sticks

TICK_S = 0.05
MIN_TAKEOFF_BATTERY = 20
LAND_BATTERY = 10
AIRBORNE_CM = 20  # height that counts as flying when no reply says so
NO_PILOT_LANDS_S = 10.0
CONTROLLER = "controller"  # the gamepad's name as an input source
RESEND_LAND_S = 4.0
TAKEOFF_ASSUMED_S = 12.0  # a real one once took 9 s to report
# A Tello can answer a take-off with a stray "error" and still fly, so a bare one is only
# believed after the drone has stayed on the ground this long.
TAKEOFF_VERDICT_S = 5.0
TAKEOFF_HELP = (
    "To find out why: disconnect, quit AutoTello, switch the drone off and on, "
    "then run: python -m autotello doctor"
)

GROUND, TAKING_OFF, FLYING, LANDING = "ground", "taking_off", "flying", "landing"


class Refused(RuntimeError):
    """The request is not safe or makes no sense right now."""


def _is_bare_error(error: BaseException) -> bool:
    return str(error).lower().endswith(": error")


class FlightController:
    def __init__(
        self,
        client: TelloClient,
        log: EventLog,
        clock=time.monotonic,
        guard: Guard | None = None,
        eyes: Eyes | None = None,
    ):
        self.client, self.log, self._clock = client, log, clock
        self.arbiter = Arbiter(clock)
        self.guard = guard
        self.eyes = eyes
        self.guard_action = "clear"
        self.mode = GROUND
        self.sticks = HOVER
        self.pilots = 0  # connected browsers and controllers
        self.airborne_since: float | None = None
        self._lock = threading.RLock()
        self._reply: Future | None = None
        self._mode_since = clock()
        self._land_sent = 0.0
        self._land_replies: list[Future] = []
        self._down_since: float | None = None
        self._pilot_seen = clock()
        self._stale = False
        self._no_pilot_warned = False
        self._controller_used = False  # during this flight
        self._controller_lost: float | None = None
        self._moving: tuple[int, float, Sticks] | None = None
        self._move_id = 0
        state = client.state
        if state and client.state_is_fresh and state.h > AIRBORNE_CM:
            self._set_mode(FLYING)  # we reconnected to a drone that is already up
        self._closed = threading.Event()
        self._thread = threading.Thread(target=self._run, name="flight", daemon=True)

    def start(self) -> FlightController:
        self._thread.start()
        return self

    # -- requests ---------------------------------------------------------

    def take_off(self, source: str = "you") -> None:
        with self._lock:
            state = self.client.state
            if self.mode != GROUND:
                raise Refused("The drone is already in the air.")
            if not state or not self.client.state_is_fresh:
                raise Refused("No telemetry from the drone, so take-off is blocked.")
            if state.bat < MIN_TAKEOFF_BATTERY:
                raise Refused(
                    f"Battery is at {state.bat}%. Take-off needs at least {MIN_TAKEOFF_BATTERY}%."
                )
            self.client.forget_waiting()
            self._set_mode(TAKING_OFF)
            self._controller_used = source == CONTROLLER
            self._reply = self.client.send("takeoff", source)

    def land(self, source: str = "you") -> None:
        """Always sent, whatever we believe the drone is doing."""
        with self._lock:
            if self.mode != GROUND:
                self._set_mode(LANDING)
            self._send_land(source)

    def emergency(self, source: str = "you") -> None:
        """Cut the motors. The drone drops."""
        for _ in range(3):  # no lock: nothing may delay this
            self.client.send("emergency", source)
        with self._lock:
            self._reply = None
            self._set_mode(GROUND)

    def controller_lost(self) -> None:
        """Whoever was flying with it may not have noticed: hover, warn, then land."""
        with self._lock:
            self.arbiter.forget(CONTROLLER)
            if self.mode in (TAKING_OFF, FLYING) and self._controller_used:
                self._controller_lost = self._clock()
                self.log.emit(
                    "warning",
                    text=f"Controller disconnected. Landing in {NO_PILOT_LANDS_S:.0f} s unless you take over",
                )

    def controller_back(self) -> None:
        self._controller_lost = None

    @property
    def flight_seconds(self) -> float:
        since = self.airborne_since
        return self._clock() - since if since is not None else 0.0

    # -- the loop ---------------------------------------------------------

    def _run(self) -> None:
        due = self._clock()
        while not self._closed.is_set():
            try:
                self.tick()
            except Exception as error:  # the loop must outlive any bug in one tick
                self.log.emit("warning", text=f"Flight loop error: {type(error).__name__}: {error}")
                self.client.rc(0, 0, 0, 0)
            due = max(due + TICK_S, self._clock())
            self._closed.wait(max(0.0, due - self._clock()))

    def tick(self) -> None:
        with self._lock:
            now, state = self._clock(), self.client.state
            fresh = self.client.state_is_fresh
            if self.guard and self.eyes:
                self.guard.see(self.eyes.reading)
            if self.pilots:
                self._pilot_seen, self._no_pilot_warned = now, False
            if fresh == self._stale:
                self._stale = not fresh
                if self._stale and self.mode != GROUND:
                    self.log.emit("warning", text="Telemetry stopped arriving")
            if self.mode == TAKING_OFF:
                self._tick_takeoff(now, state, fresh)
            elif self.mode == LANDING:
                self._tick_landing(now, state, fresh)
            if self.mode == FLYING:
                self._tick_flying(now, state, fresh)
            else:
                self._track(HOVER, now)

    def _tick_takeoff(self, now, state, fresh) -> None:
        # No rc here: the drone is climbing by itself.
        up = bool(state and fresh and state.h > AIRBORNE_CM)
        waited = now - self._mode_since
        error = None
        if self._reply and self._reply.done():
            error = self._reply.exception()
            if not error:
                self._set_mode(FLYING)
                return
        if up:
            # The reply was lost, or was a stray "error". Take over once the climb is done.
            if waited > TAKEOFF_ASSUMED_S or (error and waited > 1.0 and state.vgz == 0):
                self._set_mode(FLYING)
        elif error and (waited > TAKEOFF_VERDICT_S or not _is_bare_error(error)):
            self.log.emit("warning", text=f"The drone did not take off. {error}. {TAKEOFF_HELP}")
            self._set_mode(GROUND)

    def _tick_landing(self, now, state, fresh) -> None:
        for reply in self._land_replies:  # any of them: a repeat may be the one answered
            if reply.done():
                error = reply.exception()
                if not error or "motor stop" in str(error).lower():
                    self._set_mode(GROUND)
                    return
        descending = bool(state and fresh and state.vgz != 0)
        still = bool(state and fresh and state.h <= 10 and state.vgz == 0)
        self._down_since = (self._down_since or now) if still else None
        if self._down_since and now - self._down_since > 2.0:
            self._set_mode(GROUND)
        elif now - self._land_sent > RESEND_LAND_S and not descending:
            self._send_land("safety")

    def _tick_flying(self, now, state, fresh) -> None:
        if state and fresh and state.bat <= LAND_BATTERY:
            self._land_because(f"Battery at {state.bat}%")
            return
        alone = now - self._pilot_seen
        if alone > 1.0 and not self._no_pilot_warned:
            self._no_pilot_warned = True
            self.log.emit("warning", text=f"No one at the controls. Landing in {NO_PILOT_LANDS_S:.0f} s")
        if alone > NO_PILOT_LANDS_S:
            self._land_because("No one at the controls")
            return
        self.sticks = self.arbiter.decide()
        if self.sticks:
            self._controller_lost = None  # someone is flying
            self._controller_used |= self.arbiter.source == CONTROLLER
        elif self._controller_lost and now - self._controller_lost > NO_PILOT_LANDS_S:
            self._land_because("Controller disconnected")
            return
        self._track(self.sticks, now)
        self._guard()
        s = self.sticks
        self.client.rc(s.side, s.ahead, s.up, s.turn)

    def _guard(self) -> None:
        if not self.guard:
            return
        action = "clear"
        if self.guard.enabled:
            wanted = self.sticks
            self.sticks, action = self.guard.limit(wanted)
        if action != self.guard_action and action in ("stop", "blind"):
            distance = self.guard.distance
            text = (
                "Held back: can't see well enough ahead"
                if distance is None
                else f"Held back: obstacle {distance:.1f} m ahead"
            )
            self.log.emit("guard", text=text)
        self.guard_action = action

    # -- helpers ----------------------------------------------------------

    def _land_because(self, reason: str) -> None:
        self.log.emit("warning", text=f"{reason}: landing")
        self.land("safety")

    def _send_land(self, source: str) -> None:
        self._land_sent = self._clock()
        self._land_replies.append(self.client.send("land", source))

    def _set_mode(self, mode: str) -> None:
        if mode == self.mode:
            return
        self.mode, self._mode_since, self._down_since = mode, self._clock(), None
        self.sticks = HOVER
        self._land_replies = []
        if mode == GROUND:
            self.client.forget_waiting()
            self.airborne_since = self._controller_lost = None
            self._controller_used = False
        elif self.airborne_since is None:
            self.airborne_since = self._clock()
        self.log.emit("mode", mode=mode)

    def _track(self, sticks: Sticks, now: float) -> None:
        """Log one entry per movement instead of twenty a second."""
        if self._moving and (not sticks or sticks.describe() != self._moving[2].describe()):
            number, since, _ = self._moving
            self.log.emit("sticks_end", id=number, seconds=round(now - since, 1))
            self._moving = None
        if sticks and not self._moving:
            self._move_id += 1
            self._moving = (self._move_id, now, sticks)
            source = CONTROLLER if self.arbiter.source == CONTROLLER else "you"
            self.log.emit("sticks_start", id=self._move_id, source=source, text=sticks.describe())

    def close(self) -> None:
        """Stop the loop. Land first: see `ControlCenter.shutdown`."""
        self._closed.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)


def wait_until_down(flight: FlightController, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while flight.mode != GROUND and time.monotonic() < deadline:
        time.sleep(0.05)
    return flight.mode == GROUND
